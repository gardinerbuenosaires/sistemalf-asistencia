import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional
from datetime import date, timedelta
from collections import defaultdict
from db.database import db_session, get_config
from auth.core import require_permiso, check_asignar_vacaciones, check_no_es_correccion_propia

router = APIRouter(prefix="/api/asistencia", tags=["asistencia_mensual"])
logger = logging.getLogger(__name__)

# ── Mapeo estado evaluador → letra planilla ────────────────────────────────────
_EST_SIMPLE = {
    "ok": "I", "salida_anticipada": "I", "sin_salida": "I",
    "tarde": "T", "tarde_y_salida_anticipada": "T", "tarde_y_sin_salida": "T",
    "ausente": "A!!!", "franco": "F", "ft": "FT",
    "b1_ausente": "A!!!", "b2_ausente": "A!!!",
    "nf": "NF", "duda": "!",
}
_EST_B1 = {**_EST_SIMPLE, "b1_ausente": "A!!!", "b2_ausente": "I"}
_EST_B2 = {
    "ok": "I", "salida_anticipada": "I", "sin_salida": "I",
    "tarde": "I",                        # tarde afecta la entrada del b1
    "tarde_y_salida_anticipada": "I",
    "tarde_y_sin_salida": "I",
    "ausente": "A!!!", "franco": "F", "ft": "FT",
    "b1_ausente": "I", "b2_ausente": "A!!!",
    "nf": "NF", "duda": "!",
}

CONTABLES     = {"I", "T", "F", "FT", "FD", "V", "L", "LSG", "S", "NF", "CP"}
# Días efectivamente trabajados (presencia real). MT trabajado se suma aparte por bloque.
# CP presente cuenta como trabajado (equivale a la presencia que antes se mostraba como "I").
TRABAJADOS    = {"I", "T", "FT", "NF", "CP"}
LETRAS_VALIDAS = {"ILT", "LSG", "L", "E", "V", "S", "FT", "FD", "F", "@", "NF", "A", "CP", "CO"}
DIAS_SEMANA   = ["lu", "ma", "mi", "ju", "vi", "sá", "do"]


# ── Días con fichadas (para detectar fichadas que nadie evalúa) ───────────────
def _dias_con_fichadas(conn, eids, f0, f1) -> dict:
    """{empleado_id: {fechas}} con fichadas propias de ese día.

    Una fichada de madrugada (antes de las 06:00) cuando el día anterior tenía
    horario es la salida del turno noche anterior: no cuenta para el día.
    """
    if not eids:
        return {}
    ph = ",".join("?" * len(eids))
    f_ant = (date.fromisoformat(f0) - timedelta(days=1)).isoformat()
    con_horario = {
        (r["empleado_id"], r["fecha"]) for r in conn.execute(
            f"SELECT empleado_id, fecha FROM planificacion "
            f"WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=? AND horario_id IS NOT NULL",
            (*eids, f_ant, f1)
        ).fetchall()
    }
    dias: dict[int, set] = defaultdict(set)
    for r in conn.execute(
        f"SELECT empleado_id, date(timestamp) AS fecha, substr(timestamp, 12, 5) AS hora "
        f"FROM fichajes WHERE empleado_id IN ({ph}) AND date(timestamp)>=? AND date(timestamp)<=?",
        (*eids, f0, f1)
    ).fetchall():
        if r["hora"] < "06:00":
            ayer = (date.fromisoformat(r["fecha"]) - timedelta(days=1)).isoformat()
            if (r["empleado_id"], ayer) in con_horario:
                continue
        dias[r["empleado_id"]].add(r["fecha"])
    return dias


# ── Resolución de una celda/bloque ────────────────────────────────────────────
def _resolver(eid, fecha, bloque, f_ing, f_egr, nov_map, ali_set, res_map, plan_map,
              fich_dias=None):
    if f_ing and fecha < f_ing:
        return {"letra": "O", "tipo": "antes_ingreso"}
    if f_egr and fecha >= f_egr:
        return {"letra": "X", "tipo": "liquidacion"}

    # 1. Novedad manual: bloque específico primero, luego bloque=0 (día entero)
    nov = nov_map.get((eid, fecha, bloque))
    if nov is None and bloque != 0:
        nov = nov_map.get((eid, fecha, 0))
    if nov:
        if nov["tipo"] == "CP":
            # CP presente se muestra como "CP" (no "I") para diferenciarlo de una
            # presencia real. Si tiene reemplazante y B no cubrió, queda ausente.
            letra_cp = "CP"
            if nov.get("reemplazante_id"):
                # CP con reemplazante: presente solo si B cubrió (según el evaluador).
                res = res_map.get((eid, fecha))
                if res:
                    if bloque == 2:
                        cubierto = not res.get("b2_ausente")
                    elif bloque == 1:
                        cubierto = not res.get("b1_ausente")
                    else:
                        cubierto = res.get("estado") != "ausente"
                    letra_cp = "CP" if cubierto else "A"
            r = {"letra": letra_cp, "tipo": "normal", "cp": True, "nov_id": nov["id"],
                 "reemplazante_id": nov.get("reemplazante_id"),
                 **({"cp_no_cubierto": True} if letra_cp == "A" else {})}
        else:
            r = {"letra": nov["tipo"], "tipo": "normal", "nov_id": nov["id"]}
        if nov.get("descripcion"):
            r["descripcion"] = nov["descripcion"]
        if nov.get("creado_por"):
            r["creado_por"] = nov["creado_por"]
        return r

    # 2. Aliviada (solo bloques 1 y 2)
    if bloque in (1, 2) and (eid, fecha, bloque) in ali_set:
        return {"letra": "@", "tipo": "normal"}

    # 3. Resultado automático del evaluador
    res = res_map.get((eid, fecha))
    if res:
        # Bloque MT (no aplica): mostrar dash o highlight si vino inesperadamente
        if bloque == 1 and res.get("b1_mt"):
            if res.get("b1_entrada"):
                return {"letra": "MT", "tipo": "mt_trabajado"}
            return {"letra": "MT", "tipo": "mt"}
        if bloque == 2 and res.get("b2_mt"):
            if res.get("b2_entrada"):
                return {"letra": "MT", "tipo": "mt_trabajado"}
            return {"letra": "MT", "tipo": "mt"}

        estado = res["estado"]

        # Planificado sin horario (típicamente sin calendario): no se puede
        # evaluar. Antes se mostraba "I" aunque no hubiera fichado.
        if estado == "sin_horario":
            fichado = bool(fich_dias) and fecha in fich_dias.get(eid, ())
            return {"letra": None, "tipo": "sin_calendario", "fichado": fichado}

        if estado == "no_iniciado":
            return {"letra": None, "tipo": "no_iniciado"}

        if estado.endswith("_b2_ni"):
            if bloque == 2:
                return {"letra": None, "tipo": "no_iniciado"}
            base = estado[:-6]  # strip "_b2_ni"
            mapa = _EST_B1 if bloque == 1 else _EST_SIMPLE
            letra = mapa.get(base)
            if letra:
                return {"letra": letra, "tipo": "normal"}

        # Duda causada por un bloque con solo salida: el otro bloque completo muestra como presente
        if estado == "duda":
            if bloque == 1 and res.get("b1_entrada"):
                return {"letra": "I", "tipo": "normal"}
            if bloque == 2 and res.get("b2_entrada"):
                return {"letra": "I", "tipo": "normal"}

        # Si b1 es MT, el estado representa solo b2 evaluado como bloque simple → usar _EST_B1 para bloque 2
        if bloque == 2 and res.get("b1_mt"):
            mapa = _EST_B1
        else:
            mapa = _EST_B1 if bloque == 1 else (_EST_B2 if bloque == 2 else _EST_SIMPLE)
        letra  = mapa.get(estado)
        if letra:
            ft_pendiente = estado == "ft" and not res["horario_id"]
            return {"letra": letra, "tipo": "normal", **({"ft_pendiente": True} if ft_pendiente else {})}

    # 4. Planificacion (futuro o sin procesar)
    plan = plan_map.get((eid, fecha))
    if plan:
        if plan["es_franco"]:
            return {"letra": "F", "tipo": "normal"}
        if plan["horario_id"]:
            if bloque == 1 and not plan.get("b1_aplica", 1):
                return {"letra": "MT", "tipo": "mt"}
            if bloque == 2 and not plan.get("b2_aplica", 1):
                return {"letra": "MT", "tipo": "mt"}
            return {"letra": None, "tipo": "pendiente"}

    # 5. Fichó pero no hay nada que lo evalúe (sin planificación: calendario
    #    faltante o quitado). Sin este aviso la celda queda en blanco.
    if fich_dias and fecha in fich_dias.get(eid, ()):
        return {"letra": None, "tipo": "sin_calendario", "fichado": True}

    return {"letra": None, "tipo": "sin_plan"}


def _fmt(v: float):
    """Devuelve int si es entero, float si tiene decimal."""
    return int(v) if v == int(v) else v


def _calcular_control(fechas, f_egr, celdas, cortado, f0, f1, hoy_str):
    dias_duda          = []
    dias_faltantes     = []
    dias_ausentes_sc   = []
    dias_activos       = 0

    for fecha in fechas:
        celda = celdas[fecha]
        if cortado or celda.get("es_cortado_dia"):
            bloques = [celda["b1"], celda["b2"]]
        else:
            bloques = [celda]

        # Día entero fuera del período activo del empleado → ignorar
        if all(b["tipo"] in ("antes_ingreso", "liquidacion") for b in bloques):
            continue

        dias_activos += 1
        dia_num = int(fecha[8:])

        if any(b.get("letra") == "!" for b in bloques):
            dias_duda.append(dia_num)
            continue  # duda ≠ faltante

        if any(b.get("letra") == "A!!!" for b in bloques):
            dias_ausentes_sc.append(dia_num)
            continue  # ausente sin confirmar ≠ faltante

        if any(b["tipo"] in ("pendiente", "sin_plan", "no_iniciado", "sin_calendario") for b in bloques):
            dias_faltantes.append(dia_num)

    f1_mas1 = (date.fromisoformat(f1) + timedelta(days=1)).isoformat()
    tiene_egreso_mes = bool(f_egr) and f0 <= f_egr <= f1_mas1

    # Ventana de alerta: últimos 5 días del mes
    ventana_desde = (date.fromisoformat(f1) - timedelta(days=4)).isoformat()
    en_ventana    = hoy_str >= ventana_desde

    extra = {"dias_ausentes_sc": dias_ausentes_sc} if dias_ausentes_sc else {}

    if dias_activos < 3:
        if tiene_egreso_mes:
            return {"estado": "liquidacion", **extra}
        return {"estado": "vacio", **extra}
    if not dias_duda and not dias_faltantes:
        if dias_ausentes_sc:
            return {"estado": "ausentes_sc", **extra}
        return {"estado": "liquidacion" if tiene_egreso_mes else "completado"}
    if dias_duda and not dias_faltantes:
        return {"estado": "revisar", "dias_duda": dias_duda, **extra}
    if not dias_duda:
        # Solo días faltantes: detalle solo en la ventana final
        if en_ventana:
            return {"estado": "faltan", "dias_faltantes": dias_faltantes, **extra}
        return {"estado": "en_curso", **extra}
    # Hay duda Y faltantes: siempre mostrar duda, faltantes solo en ventana
    if en_ventana:
        return {"estado": "mixto", "dias_duda": dias_duda, "dias_faltantes": dias_faltantes}
    return {"estado": "revisar", "dias_duda": dias_duda}


def get_control_estados_batch(conn, eids: list, f0: str, f1: str) -> dict:
    """
    Devuelve {empleado_id: estado_control} para una lista de empleados en el período f0-f1.
    Usa la misma lógica que la planilla (_resolver + _calcular_control).
    Premios lo importa para saber si el empleado tiene asistencia completada.
    """
    if not eids:
        return {}

    fechas = []
    d = date.fromisoformat(f0)
    last = date.fromisoformat(f1)
    while d <= last:
        fechas.append(d.isoformat())
        d += timedelta(days=1)

    ph = ",".join("?" * len(eids))

    emp_rows = conn.execute(
        f"SELECT id, fecha_ingreso, fecha_egreso FROM empleados WHERE id IN ({ph})", eids
    ).fetchall()

    # Tipo de horario predominante por empleado (para saber si es cortado)
    cortado_rows = conn.execute(f"""
        SELECT p.empleado_id, h.tipo
        FROM planificacion p
        JOIN horarios h ON h.id = p.horario_id
        WHERE p.empleado_id IN ({ph}) AND p.fecha >= ? AND p.fecha <= ?
          AND p.horario_id IS NOT NULL
        ORDER BY p.fecha DESC
    """, (*eids, f0, f1)).fetchall()
    cortado_map = {}
    for r in cortado_rows:
        if r["empleado_id"] not in cortado_map:
            cortado_map[r["empleado_id"]] = (r["tipo"] == "cortado")

    planes = conn.execute(
        f"SELECT p.empleado_id, p.fecha, p.es_franco, p.horario_id, h.tipo AS horario_tipo, "
        f"COALESCE(hb1.aplica,1) AS b1_aplica, COALESCE(hb2.aplica,1) AS b2_aplica "
        f"FROM planificacion p LEFT JOIN horarios h ON h.id=p.horario_id "
        f"LEFT JOIN horarios_bloques hb1 ON hb1.horario_id=p.horario_id AND hb1.bloque=1 "
        f"LEFT JOIN horarios_bloques hb2 ON hb2.horario_id=p.horario_id AND hb2.bloque=2 "
        f"WHERE p.empleado_id IN ({ph}) AND p.fecha>=? AND p.fecha<=?",
        (*eids, f0, f1)
    ).fetchall()

    resultados = conn.execute(
        f"SELECT empleado_id, fecha, estado, horario_id, b1_mt, b2_mt, b1_entrada, b2_entrada "
        f"FROM resultados_dia WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
        (*eids, f0, f1)
    ).fetchall()

    novedades = conn.execute(
        f"SELECT id, empleado_id, fecha, bloque, tipo, descripcion, creado_por "
        f"FROM novedades WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
        (*eids, f0, f1)
    ).fetchall()

    aliviadas = conn.execute(
        f"SELECT empleado_id, fecha, bloque FROM aliviadas "
        f"WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
        (*eids, f0, f1)
    ).fetchall()

    plan_map = {(r["empleado_id"], r["fecha"]): dict(r) for r in planes}
    res_map  = {
        (r["empleado_id"], r["fecha"]): {
            "estado": r["estado"], "horario_id": r["horario_id"],
            "b1_mt": r["b1_mt"], "b2_mt": r["b2_mt"],
            "b1_entrada": r["b1_entrada"], "b2_entrada": r["b2_entrada"],
        }
        for r in resultados
    }
    nov_map = {}
    for n in novedades:
        nov_map[(n["empleado_id"], n["fecha"], n["bloque"])] = {
            "id": n["id"], "tipo": n["tipo"],
            "descripcion": n["descripcion"], "creado_por": n["creado_por"],
        }
    ali_set = {(a["empleado_id"], a["fecha"], a["bloque"]) for a in aliviadas}
    fich_dias = _dias_con_fichadas(conn, eids, f0, f1)

    hoy_str = date.today().isoformat()
    resultado = {}

    for emp in emp_rows:
        eid   = emp["id"]
        f_ing = (emp["fecha_ingreso"] or "")[:10]
        f_egr = (emp["fecha_egreso"]  or "")[:10]
        cortado = cortado_map.get(eid, False)

        celdas = {}
        for fecha in fechas:
            plan = plan_map.get((eid, fecha))
            dia_cortado = plan and plan.get("horario_tipo") == "cortado"
            if cortado or dia_cortado:
                b1 = _resolver(eid, fecha, 1, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                b2 = _resolver(eid, fecha, 2, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                celdas[fecha] = {"b1": b1, "b2": b2, "es_cortado_dia": bool(dia_cortado)}
            else:
                c = _resolver(eid, fecha, 0, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                celdas[fecha] = c

        ctrl = _calcular_control(fechas, f_egr, celdas, cortado, f0, f1, hoy_str)
        resultado[eid] = ctrl["estado"]

    return resultado


def _build_dias(fechas, feriados):
    return [
        {
            "fecha": f,
            "num":   int(f[8:]),
            "dow":   DIAS_SEMANA[date.fromisoformat(f).weekday()],
            "feriado": f in feriados,
            "domingo": date.fromisoformat(f).weekday() == 6,
        }
        for f in fechas
    ]


# ── Aviso "sin calendario" por empleado ───────────────────────────────────────
def _info_sin_calendario(conn, grupos, f1) -> dict:
    """{empleado_id: info} para el distintivo SIN CAL. de la planilla.

    Aparece si el mes tiene días marcados como sin calendario, o si el mes está
    en curso y el empleado activo no tiene calendario vigente. Consume y borra
    la clave auxiliar `_dias_sc` de cada empleado.
    """
    hoy = date.today().isoformat()
    emps = [e for g in grupos.values() for e in g]
    if not emps:
        return {}
    eids = [e["id"] for e in emps]
    ph = ",".join("?" * len(eids))

    vigentes = {r["empleado_id"] for r in conn.execute(
        f"SELECT DISTINCT empleado_id FROM asignaciones WHERE empleado_id IN ({ph}) "
        f"AND fecha_desde<=? AND (fecha_hasta IS NULL OR fecha_hasta>?)",
        (*eids, hoy, hoy)
    ).fetchall()}

    quitadas: dict[int, dict] = {}
    for r in conn.execute(
        f"SELECT a.empleado_id, a.fecha_hasta, c.nombre AS calendario, u.nombre AS quien "
        f"FROM asignaciones a "
        f"LEFT JOIN calendarios c ON c.id = a.calendario_id "
        f"LEFT JOIN usuarios u ON u.id = a.quitado_por "
        f"WHERE a.empleado_id IN ({ph}) AND a.quitado_en IS NOT NULL "
        f"ORDER BY a.quitado_en DESC",
        tuple(eids)
    ).fetchall():
        quitadas.setdefault(r["empleado_id"], {
            "fecha": r["fecha_hasta"], "calendario": r["calendario"], "quien": r["quien"],
        })

    info = {}
    mes_en_curso = f1 >= hoy
    for e in emps:
        eid, dias_sc = e["id"], e.pop("_dias_sc")
        activo = not e["fecha_egreso"] or e["fecha_egreso"] > hoy
        vigente = eid in vigentes
        if not dias_sc and (vigente or not mes_en_curso or not activo):
            continue
        # Último día con planificación evaluable (horario o franco) antes del
        # primer día marcado: es donde se cortó el calendario.
        tope = dias_sc[0] if dias_sc else hoy
        ultimo = conn.execute(
            "SELECT MAX(fecha) FROM planificacion WHERE empleado_id=? AND fecha<? "
            "AND (horario_id IS NOT NULL OR es_franco=1)",
            (eid, tope)
        ).fetchone()[0]
        quitada = quitadas.get(eid)
        if quitada and quitada["fecha"] > (dias_sc[-1] if dias_sc else hoy):
            quitada = None  # la quitaron después: no explica estos días
        info[eid] = {
            "vigente":     vigente,
            "dias":        [int(f[8:]) for f in dias_sc],
            "ultimo_plan": ultimo,
            "quitado":     quitada,
        }
    return info


# ── Arrastre del saldo de francos ─────────────────────────────────────────────
# El saldo con que arranca un mes es el saldo final del anterior, y así hacia
# atrás hasta `francos_arrastre_desde`:
#
#   saldo final de k = el cargado a mano para k, si lo hay;
#                      si no, saldo final de k-1 + (FD − FT de k)
#
# Se suma cada vez, no se guarda: cualquier cambio en un mes (una letra, un
# saldo cargado a mano) se ve en todos los siguientes. Lo único que se guarda
# es el FD − FT de los meses cerrados, que no pueden cambiar; reabrir un mes
# lo descarta (ver periodos_cerrados.reabrir_periodo).

def _mes_anterior(mes: str) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    return f"{a}-{m-1:02d}" if m > 1 else f"{a-1}-12"


def _mes_siguiente(mes: str) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    return f"{a}-{m+1:02d}" if m < 12 else f"{a+1}-01"


def _movimiento_francos(mes: str) -> dict:
    """{empleado_id: FD − FT del mes}. Si el mes está cerrado, se calcula una
    sola vez y queda guardado."""
    from api.periodos_cerrados import es_periodo_cerrado
    with db_session() as conn:
        cerrado = es_periodo_cerrado(conn, int(mes[:4]), int(mes[5:7]))
        if cerrado:
            rows = conn.execute(
                "SELECT empleado_id, movimiento FROM francos_movimiento WHERE mes=?", (mes,)
            ).fetchall()
            if rows:
                return {r["empleado_id"]: r["movimiento"] for r in rows}

    datos = _asistencia_datos(mes, arrastre=False)
    mov = {
        e["id"]: e["totales"].get("FD", 0) - e["totales"].get("FT", 0)
        for g in ("TM", "TN", "CO", "ST") for e in datos[g]
    }
    if cerrado and mov:
        with db_session() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO francos_movimiento (empleado_id, mes, movimiento) "
                "VALUES (?,?,?)",
                [(eid, mes, v) for eid, v in mov.items()],
            )
    return mov


def _transporte_francos(mes: str, eids: list) -> dict:
    """{empleado_id: saldo con que arranca el mes}."""
    mes_ant = _mes_anterior(mes)
    with db_session() as conn:
        desde = (get_config(conn, "francos_arrastre_desde", "") or "").strip()
        # Hasta el mes en que arranca la cuenta, como siempre: solo lo cargado
        # a mano para el mes anterior.
        encadena = bool(desde) and mes > desde
        ph = ",".join("?" * len(eids))
        manual = {
            (r["empleado_id"], r["mes"]): r["saldo"]
            for r in conn.execute(
                f"SELECT empleado_id, mes, saldo FROM saldo_francos "
                f"WHERE empleado_id IN ({ph}) AND mes>=? AND mes<=?",
                (*eids, _mes_anterior(desde) if encadena else mes_ant, mes_ant),
            ).fetchall()
        }

    if not encadena:
        return {eid: manual.get((eid, mes_ant), 0) for eid in eids}

    base = _mes_anterior(desde)
    saldo = {eid: manual.get((eid, base), 0) for eid in eids}
    k = desde
    while k <= mes_ant:
        mov = _movimiento_francos(k)
        for eid in eids:
            if (eid, k) in manual:
                saldo[eid] = manual[(eid, k)]
            else:
                saldo[eid] += mov.get(eid, 0)
        k = _mes_siguiente(k)
    return saldo


# ── Lógica de datos del mes (compartida entre /mensual y /mensual/excel) ───────
def _asistencia_datos(mes: str, arrastre: bool = True) -> dict:
    """`arrastre=False` deja el transporte en 0: es para calcular solo el
    movimiento del mes sin arrastrar los anteriores (ver _movimiento_francos)."""
    try:
        año, m = int(mes[:4]), int(mes[5:7])
        primer_dia = date(año, m, 1)
        ultimo_dia = (
            date(año + 1, 1, 1) - timedelta(days=1) if m == 12
            else date(año, m + 1, 1) - timedelta(days=1)
        )
    except Exception:
        raise HTTPException(400, "Formato de mes inválido (YYYY-MM)")

    fechas = []
    d = primer_dia
    while d <= ultimo_dia:
        fechas.append(d.isoformat())
        d += timedelta(days=1)
    f0, f1 = fechas[0], fechas[-1]

    with db_session() as conn:
        feriados = {
            r["fecha"][:10] for r in conn.execute(
                "SELECT fecha FROM feriados WHERE fecha >= ? AND fecha <= ?", (f0, f1)
            ).fetchall()
        }

        # Empleados: activos + desvinculados que trabajaron algun dia del mes.
        # `fecha_egreso` es el primer dia NO trabajado, asi que basta con que sea
        # posterior al 1ro: quien se fue el 1ro del mes siguiente trabajo el mes
        # entero y tiene que aparecer. Exigir ademas `<= fin de mes` lo dejaba
        # afuera de los dos meses, el trabajado y el siguiente.
        emp_rows = conn.execute("""
            WITH freq AS (
                SELECT p.empleado_id, h.tipo, t.nombre AS turno_nombre,
                       COUNT(*) AS cnt,
                       ROW_NUMBER() OVER (
                           PARTITION BY p.empleado_id ORDER BY COUNT(*) DESC
                       ) AS rn
                FROM planificacion p
                JOIN horarios h ON h.id = p.horario_id
                LEFT JOIN turnos t ON t.id = h.turno_id
                WHERE p.fecha >= ? AND p.fecha <= ? AND p.horario_id IS NOT NULL
                GROUP BY p.empleado_id, h.tipo, t.nombre
            )
            SELECT e.id, e.user_id, e.nombre, e.apellido, c.nombre AS cargo,
                   e.fecha_ingreso, e.fecha_egreso, e.en_dispositivo, e.activo,
                   e.tipo AS tipo_emp,
                   u.tipo AS hipo, u.turno_nombre
            FROM empleados e
            LEFT JOIN cargos c ON c.id = e.cargo_id
            LEFT JOIN freq u ON u.empleado_id = e.id AND u.rn = 1
            WHERE e.tipo NOT IN ('acceso', 'parking')
              AND (e.fecha_ingreso IS NULL OR e.fecha_ingreso <= ?)
              AND (e.activo = 1 OR e.fecha_egreso > ?)
            ORDER BY e.apellido, e.nombre
        """, (f0, f1, f1, f0)).fetchall()

        if not emp_rows:
            return {"mes": mes, "dias": _build_dias(fechas, feriados),
                    "TM": [], "TN": [], "CO": [], "ST": []}

        eids = [r["id"] for r in emp_rows]
        ph   = ",".join("?" * len(eids))

        planes = conn.execute(
            f"SELECT p.empleado_id, p.fecha, p.es_franco, p.horario_id, h.tipo AS horario_tipo, "
            f"COALESCE(hb1.aplica,1) AS b1_aplica, COALESCE(hb2.aplica,1) AS b2_aplica "
            f"FROM planificacion p "
            f"LEFT JOIN horarios h ON h.id = p.horario_id "
            f"LEFT JOIN horarios_bloques hb1 ON hb1.horario_id=p.horario_id AND hb1.bloque=1 "
            f"LEFT JOIN horarios_bloques hb2 ON hb2.horario_id=p.horario_id AND hb2.bloque=2 "
            f"WHERE p.empleado_id IN ({ph}) AND p.fecha>=? AND p.fecha<=?",
            (*eids, f0, f1)
        ).fetchall()

        resultados = conn.execute(
            f"SELECT empleado_id, fecha, estado, horario_id, b1_mt, b2_mt, b1_entrada, b2_entrada "
            f"FROM resultados_dia WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
            (*eids, f0, f1)
        ).fetchall()

        novedades = conn.execute(
            f"SELECT id, empleado_id, fecha, bloque, tipo, descripcion, creado_por, creado_en, reemplazante_id "
            f"FROM novedades WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
            (*eids, f0, f1)
        ).fetchall()
        # Nombres de reemplazantes (para el registro del CP)
        reemp_ids = {n["reemplazante_id"] for n in novedades if n["reemplazante_id"]}
        reemp_nombres = {}
        if reemp_ids:
            ph_r = ",".join("?" * len(reemp_ids))
            reemp_nombres = {
                r["id"]: f'{r["apellido"]}, {r["nombre"]}'
                for r in conn.execute(
                    f"SELECT id, apellido, nombre FROM empleados WHERE id IN ({ph_r})",
                    tuple(reemp_ids)
                ).fetchall()
            }

        aliviadas = conn.execute(
            f"SELECT empleado_id, fecha, bloque "
            f"FROM aliviadas WHERE empleado_id IN ({ph}) AND fecha>=? AND fecha<=?",
            (*eids, f0, f1)
        ).fetchall()

        fichajes_manuales = conn.execute(
            f"SELECT f.empleado_id, date(f.timestamp) AS fecha, "
            f"       substr(f.timestamp, 12, 5) AS hora, f.motivo_manual, "
            f"       u.nombre AS quien, f.creado_en "
            f"FROM fichajes f LEFT JOIN usuarios u ON u.id = f.cargado_por "
            f"WHERE f.empleado_id IN ({ph}) AND date(f.timestamp)>=? AND date(f.timestamp)<=? "
            f"  AND f.es_manual=1 "
            f"ORDER BY f.timestamp",
            (*eids, f0, f1)
        ).fetchall()

        overrides = conn.execute(
            f"SELECT empleado_id, grupo FROM planilla_grupo_override "
            f"WHERE empleado_id IN ({ph}) AND mes=?",
            (*eids, mes)
        ).fetchall()

        fich_dias = _dias_con_fichadas(conn, eids, f0, f1)

    # Lookup dicts
    plan_map = {(r["empleado_id"], r["fecha"]): dict(r) for r in planes}
    res_map  = {
        (r["empleado_id"], r["fecha"]): {
            "estado": r["estado"], "horario_id": r["horario_id"],
            "b1_mt": r["b1_mt"], "b2_mt": r["b2_mt"],
            "b1_entrada": r["b1_entrada"], "b2_entrada": r["b2_entrada"],
        }
        for r in resultados
    }

    fm_dias: dict[int, set] = defaultdict(set)
    fm_map: dict[int, list] = defaultdict(list)
    for f in fichajes_manuales:
        fm_dias[f["empleado_id"]].add(f["fecha"])
        fm_map[f["empleado_id"]].append({
            "fecha":  f["fecha"],
            "hora":   f["hora"],
            "quien":  f["quien"],
            "motivo": f["motivo_manual"],
            "cuando": f["creado_en"][:10] if f["creado_en"] else None,
        })
    fm_count = {eid: len(d) for eid, d in fm_dias.items()}
    nov_map  = {}
    co_map: dict[tuple, dict] = {}
    comentarios_map: dict[int, list] = defaultdict(list)
    for n in novedades:
        comentarios_map[n["empleado_id"]].append({
            "fecha": n["fecha"], "bloque": n["bloque"],
            "tipo": n["tipo"], "descripcion": n["descripcion"],
            "creado_por": n["creado_por"],
            "creado_en": n["creado_en"],
            "reemplazante_id": n["reemplazante_id"],
            "reemplazante_nombre": reemp_nombres.get(n["reemplazante_id"]) if n["reemplazante_id"] else None,
        })
        if n["tipo"] == "CO":
            co_map[(n["empleado_id"], n["fecha"])] = {
                "id": n["id"], "descripcion": n["descripcion"], "creado_por": n["creado_por"],
            }
        else:
            nov_map[(n["empleado_id"], n["fecha"], n["bloque"])] = {
                "id": n["id"], "tipo": n["tipo"], "descripcion": n["descripcion"],
                "creado_por": n["creado_por"], "reemplazante_id": n["reemplazante_id"],
            }
    ali_set       = {(a["empleado_id"], a["fecha"], a["bloque"]) for a in aliviadas}
    # Fuera de la sesión de arriba: puede calcular otros meses y guardarlos.
    transporte_map = _transporte_francos(mes, eids) if arrastre else {}
    ovr_map       = {o["empleado_id"]: o["grupo"] for o in overrides}

    grupos = {"TM": [], "TN": [], "CO": [], "ST": []}

    for emp in emp_rows:
        eid    = emp["id"]
        # El override manual pisa la clasificación por frecuencia (mes de
        # transición de turno). Sólo vale para el mes pedido: al siguiente la
        # frecuencia ya refleja el turno nuevo y no hay nada que limpiar.
        forzado = ovr_map.get(eid)
        if forzado:
            grupo = forzado
        else:
            turno = (emp["turno_nombre"] or "").lower()
            if emp["hipo"] == "cortado":
                grupo = "CO"
            elif not emp["turno_nombre"]:
                if not emp["activo"]:
                    continue
                grupo = "ST"
            elif "noche" in turno or "madrugada" in turno:
                grupo = "TN"
            else:
                grupo = "TM"
        # El grupo manda sobre el render: en CO todos los días van partidos en
        # dos bloques; en TM/TN/ST cada día se resuelve según su propio horario.
        cortado = grupo == "CO"

        f_ing = (emp["fecha_ingreso"] or "")[:10]
        f_egr = (emp["fecha_egreso"]  or "")[:10]

        celdas        = {}
        tots          = defaultdict(float)
        feriados_trab = 0.0

        for fecha in fechas:
            if cortado:
                b1 = _resolver(eid, fecha, 1, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                b2 = _resolver(eid, fecha, 2, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                celdas[fecha] = {"b1": b1, "b2": b2}
                co = co_map.get((eid, fecha))
                if co:
                    celdas[fecha]["co_comment"] = co["descripcion"]
                    celdas[fecha]["co_nov_id"]   = co["id"]
                    celdas[fecha]["co_autor"]    = co["creado_por"]
                for b in (b1, b2):
                    l = b["letra"]
                    if l and b["tipo"] == "normal" and l != "A!!!":
                        tots[l] += (1 if l == "@" else 0.5)
                        if l in CONTABLES:
                            tots["dias"] += 0.5
                        if l in TRABAJADOS:
                            tots["trabajados"] += 0.5
                    elif b["tipo"] in ("mt", "mt_trabajado"):
                        tots["dias"] += 0.5
                        if b["tipo"] == "mt_trabajado":
                            tots["trabajados"] += 0.5
                if fecha in feriados:
                    letras_feri = [b["letra"] for b in (b1, b2)
                                   if b.get("tipo") == "normal" and b.get("letra") in ("I", "T", "FT", "@", "NF", "CP")]
                    if any(l != "@" for l in letras_feri):
                        feriados_trab += 1.0
            else:
                plan = plan_map.get((eid, fecha))
                dia_cortado = plan and plan.get("horario_tipo") == "cortado"
                if dia_cortado:
                    b1 = _resolver(eid, fecha, 1, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                    b2 = _resolver(eid, fecha, 2, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                    celdas[fecha] = {"b1": b1, "b2": b2, "es_cortado_dia": True}
                    co = co_map.get((eid, fecha))
                    if co:
                        celdas[fecha]["co_comment"] = co["descripcion"]
                        celdas[fecha]["co_nov_id"]   = co["id"]
                        celdas[fecha]["co_autor"]    = co["creado_por"]
                    for b in (b1, b2):
                        l = b["letra"]
                        if l and b["tipo"] == "normal" and l != "A!!!":
                            tots[l] += (1 if l == "@" else 0.5)
                            if l in CONTABLES:
                                tots["dias"] += 0.5
                            if l in TRABAJADOS:
                                tots["trabajados"] += 0.5
                        elif b["tipo"] in ("mt", "mt_trabajado"):
                            tots["MT"] += 0.5
                            tots["dias"] += 0.5
                            if b["tipo"] == "mt_trabajado":
                                tots["trabajados"] += 0.5
                    if fecha in feriados:
                        letras_feri = [b["letra"] for b in (b1, b2)
                                       if b.get("tipo") == "normal" and b.get("letra") in ("I", "T", "FT", "@", "NF", "CP")]
                        if any(l != "@" for l in letras_feri):
                            feriados_trab += len(letras_feri) * 0.5
                else:
                    c = _resolver(eid, fecha, 0, f_ing, f_egr, nov_map, ali_set, res_map, plan_map, fich_dias)
                    co = co_map.get((eid, fecha))
                    if co:
                        c["co_comment"] = co["descripcion"]
                        c["co_nov_id"]   = co["id"]
                        c["co_autor"]    = co["creado_por"]
                    celdas[fecha] = c
                    l = c["letra"]
                    if l and c["tipo"] == "normal" and l != "A!!!":
                        tots[l] += 1.0
                        if l in CONTABLES:
                            tots["dias"] += 1.0
                        if l in TRABAJADOS:
                            tots["trabajados"] += 1.0
                        if fecha in feriados and l in ("I", "T", "FT", "NF", "CP"):
                            feriados_trab += 1.0

        transporte = transporte_map.get(eid, 0)
        saldo_mes  = transporte + tots.get("FD", 0) - tots.get("FT", 0)
        control    = _calcular_control(fechas, f_egr, celdas, cortado, f0, f1,
                                       date.today().isoformat())

        dias_sc = sorted(
            f for f, c in celdas.items()
            if any(b.get("tipo") == "sin_calendario" for b in (c, c.get("b1"), c.get("b2")) if b)
        )

        grupos[grupo].append({
            "_dias_sc":   dias_sc,
            "id":         eid,
            "cod":        emp["user_id"],
            "nombre":     emp["nombre"],
            "apellido":   emp["apellido"],
            "cargo":      emp["cargo"] or "",
            "tipo":       emp["tipo_emp"] or "normal",
            "grupo_forzado": forzado,
            "fecha_ingreso": f_ing or None,
            "fecha_egreso": f_egr or None,
            "celdas":     celdas,
            "control":    control,
            "comentarios": comentarios_map.get(eid, []),
            "fichajes_manuales": fm_map.get(eid, []),
            "totales": {
                **{k: _fmt(v) for k, v in tots.items()},
                "transporte":         _fmt(transporte),
                "saldo_francos":      _fmt(saldo_mes),
                "feriados_trabajados": _fmt(feriados_trab),
                "FM":                 fm_count.get(eid, 0),
            },
        })

    # Asignaciones manuales: eid_fecha → nombre del usuario que asignó el horario
    # Cambios manuales de planificación: para informe central del mes
    with db_session() as conn:
        ph2 = ",".join("?" * len([r["id"] for r in emp_rows])) if emp_rows else "0"
        eids2 = [r["id"] for r in emp_rows] if emp_rows else []
        asig_rows = conn.execute(
            f"SELECT p.empleado_id, p.fecha, u.nombre as asignado_por "
            f"FROM planificacion p JOIN usuarios u ON u.id = p.creado_por "
            f"WHERE p.empleado_id IN ({ph2}) AND p.fecha>=? AND p.fecha<=? "
            f"AND p.auto_generado=0 AND p.creado_por IS NOT NULL",
            (*eids2, f0, f1)
        ).fetchall() if eids2 else []

        cambios_rows = conn.execute(
            f"SELECT p.empleado_id, p.fecha, h.nombre as horario_nombre, "
            f"u.nombre as quien, COALESCE(p.modificado_en, p.creado_en) as cuando "
            f"FROM planificacion p "
            f"JOIN horarios h ON h.id = p.horario_id "
            f"JOIN usuarios u ON u.id = COALESCE(p.modificado_por, p.creado_por) "
            f"WHERE p.empleado_id IN ({ph2}) AND p.fecha>=? AND p.fecha<=? "
            f"AND p.auto_generado=0 AND COALESCE(p.modificado_por, p.creado_por) IS NOT NULL "
            f"ORDER BY cuando",
            (*eids2, f0, f1)
        ).fetchall() if eids2 else []

        sin_cal = _info_sin_calendario(conn, grupos, f1)

    asignaciones = {f"{r['empleado_id']}_{r['fecha']}": r['asignado_por'] for r in asig_rows}

    cambios_map: dict = {}
    for r in cambios_rows:
        cambios_map.setdefault(r["empleado_id"], []).append({
            "fecha":         r["fecha"],
            "horario_nombre": r["horario_nombre"],
            "quien":         r["quien"],
            "cuando":        r["cuando"][:10] if r["cuando"] else None,
        })

    # Inyectar cambios_plan en cada empleado de cada grupo
    for turno_emps in grupos.values():
        for emp in turno_emps:
            emp["cambios_plan"] = cambios_map.get(emp["id"], [])
            emp["sin_cal"] = sin_cal.get(emp["id"])

    return {
        "mes":          mes,
        "dias":         _build_dias(fechas, feriados),
        "TM":           grupos["TM"],
        "TN":           grupos["TN"],
        "CO":           grupos["CO"],
        "ST":           grupos["ST"],
        "asignaciones": asignaciones,
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────
@router.get("/mensual")
def asistencia_mensual(mes: str = Query(None), _user=Depends(require_permiso("asistencia", "ver"))):
    if not mes:
        mes = date.today().strftime("%Y-%m")
    return _asistencia_datos(mes)


@router.get("/mensual/excel")
def asistencia_mensual_excel(mes: str = Query(None), _user=Depends(require_permiso("asistencia", "ver_todos"))):
    from io import BytesIO
    from fastapi.responses import StreamingResponse
    import openpyxl
    from openpyxl.styles import PatternFill, Font, Alignment

    if not mes:
        mes = date.today().strftime("%Y-%m")

    datos = _asistencia_datos(mes)

    with db_session() as conn:
        row = conn.execute("SELECT valor FROM configuracion WHERE clave='nombre_empresa'").fetchone()
        nombre_empresa = row["valor"].strip() if row and row["valor"] else ""

    todos = sorted(
        [{"emp": e, "cortado": False} for e in datos["TM"]] +
        [{"emp": e, "cortado": False} for e in datos["TN"]] +
        [{"emp": e, "cortado": True}  for e in datos["CO"]],
        key=lambda x: f"{x['emp']['apellido']} {x['emp']['nombre']}".lower()
    )

    COLORES = {
        "I":    ("FFFFFF", "000000"), "T":    ("FF8C00", "000000"),
        "F":    ("27AE60", "FFFFFF"), "FT":   ("27AE60", "FFFFFF"),
        "FD":   ("27AE60", "FFFFFF"), "A":    ("E74C3C", "FFFFFF"),
        "A!!!": ("7B0000", "FFFFFF"), "E":    ("FABF8F", "000000"),
        "ILT":  ("C4D79B", "000000"), "V":    ("95B3D7", "000000"),
        "L":    ("92CDDC", "000000"), "LSG":  ("B1A0C7", "000000"),
        "S":    ("DA9694", "000000"), "@":    ("FFC7CE", "000000"),
        "NF":   ("F4D03F", "7D4900"), "CP":   ("9CCC65", "1B5E20"),
        "MT":   ("E67E22", "FFFFFF"), "X":    ("808080", "FFFFFF"),
        "O":    ("404040", "FFFFFF"), "!":    ("8E44AD", "FFFFFF"),
    }

    RES_COLS   = ["saldo_francos","T","ILT","LSG","L","@","E","V","S","NF","FM","A","feriados_trabajados","dias"]
    RES_LABELS = {
        "saldo_francos":"SALDO","T":"T","ILT":"ILT","LSG":"LSG","L":"L",
        "@":"@","E":"E","V":"V","S":"S","NF":"NF","FM":"FM","A":"A",
        "feriados_trabajados":"FERI.","dias":"DÍAS",
    }

    dias = datos["dias"]
    año_n, mes_n = int(mes[:4]), int(mes[5:7])
    meses_es = ["enero","febrero","marzo","abril","mayo","junio",
                "julio","agosto","septiembre","octubre","noviembre","diciembre"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"{meses_es[mes_n-1].capitalize()} {año_n}"

    # Fila de título con nombre de empresa y período
    titulo = f"{nombre_empresa}  —  Planilla {meses_es[mes_n-1].capitalize()} {año_n}" if nombre_empresa else f"Planilla {meses_es[mes_n-1].capitalize()} {año_n}"
    ws.append([titulo])
    ws.append([])  # fila vacía de separación
    # Los encabezados y datos empiezan en fila 3
    HDR_ROW = 3

    hdr_fill  = PatternFill("solid", fgColor="1A252F")
    dom_fill  = PatternFill("solid", fgColor="4A235A")
    fer_fill  = PatternFill("solid", fgColor="1A5276")
    hdr_font  = Font(bold=True, color="FFFFFF", size=8)

    # Estilo título
    tc = ws.cell(1, 1)
    tc.value = titulo
    tc.font = Font(bold=True, size=11, color="1A252F")
    tc.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 20

    def hcell(col, text, fill=None, width=None, halign="center"):
        c = ws.cell(HDR_ROW, col, text)
        c.fill = fill or hdr_fill
        c.font = hdr_font
        c.alignment = Alignment(horizontal=halign, vertical="center", wrap_text=True)
        if width:
            ws.column_dimensions[c.column_letter].width = width
        return c

    col = 1
    hcell(col, "COD",              width=6);  col += 1
    hcell(col, "APELLIDO Y NOMBRE",width=30, halign="left"); col += 1

    day_start = col
    for dia in dias:
        fill = fer_fill if dia["feriado"] else dom_fill if dia["domingo"] else hdr_fill
        hcell(col, f"{dia['num']}\n{dia['dow']}", fill=fill, width=4.5)
        col += 1

    ws.column_dimensions[ws.cell(HDR_ROW, col).column_letter].width = 1
    col += 1  # separador

    for rc in RES_COLS:
        hcell(col, RES_LABELS[rc], width=5.5); col += 1

    ctrl_col = col
    hcell(col, "CONTROL", width=20, halign="left"); col += 1

    ws.column_dimensions[ws.cell(HDR_ROW, col).column_letter].width = 1
    col += 1  # separador antes de días trabajados
    trab_col = col
    hcell(col, "DÍAS TRABAJADOS EFECTIVOS", fill=PatternFill("solid", fgColor="2E7D32"), width=9)

    ws.freeze_panes = f"C{HDR_ROW + 1}"
    ws.row_dimensions[HDR_ROW].height = 30

    def fmt_dias(arr):
        return ", ".join(str(x) for x in arr[:6]) + ("…" if len(arr) > 6 else "")

    for row_i, item in enumerate(todos, start=HDR_ROW + 1):
        emp = item["emp"]
        es_co = item["cortado"]

        c = ws.cell(row_i, 1, emp.get("cod") or "")
        c.alignment = Alignment(horizontal="center"); c.font = Font(size=8)

        c = ws.cell(row_i, 2, f"{emp['apellido']}, {emp['nombre']}")
        c.alignment = Alignment(horizontal="left"); c.font = Font(size=8)

        col = day_start
        for dia in dias:
            fecha  = dia["fecha"]
            celda  = emp["celdas"].get(fecha, {})
            if es_co or celda.get("es_cortado_dia"):
                b1 = celda.get("b1") or {"letra": None, "tipo": "sin_plan"}
                b2 = celda.get("b2") or {"letra": None, "tipo": "sin_plan"}
                l1, l2 = b1.get("letra") or "", b2.get("letra") or ""
                text     = f"{l1}/{l2}" if (l1 or l2) else ""
                bg_letra = l1 or l2
                tipo     = b1.get("tipo", "sin_plan")
            else:
                l        = celda.get("letra") or ""
                text     = l
                bg_letra = l
                tipo     = celda.get("tipo", "sin_plan")

            c = ws.cell(row_i, col, text)
            c.alignment = Alignment(horizontal="center", vertical="center")
            if tipo == "antes_ingreso":
                c.fill = PatternFill("solid", fgColor="000000")
                c.font = Font(size=7, bold=True, color="000000")
            elif tipo == "liquidacion":
                c.fill = PatternFill("solid", fgColor="5D6D7E")
                c.font = Font(size=7, bold=True, color="FFFFFF")
            elif bg_letra in COLORES:
                bg, fg = COLORES[bg_letra]
                c.fill = PatternFill("solid", fgColor=bg)
                c.font = Font(size=7, bold=True, color=fg)
            else:
                c.font = Font(size=7)
            col += 1

        col += 1  # separador

        for rc in RES_COLS:
            v = (emp.get("totales") or {}).get(rc, 0) or 0
            c = ws.cell(row_i, col, v if v != 0 else "")
            c.alignment = Alignment(horizontal="center"); c.font = Font(size=8)
            col += 1

        ctrl = emp.get("control") or {}
        estado = ctrl.get("estado", "")
        dd, df, da = ctrl.get("dias_duda",[]), ctrl.get("dias_faltantes",[]), ctrl.get("dias_ausentes_sc",[])
        sc = f" · A!!! ({fmt_dias(da)})" if da else ""
        ctrl_txt = {
            "completado":  "COMPLETADO",
            "liquidacion": "LIQ. FINAL",
        }.get(estado, "")
        if not ctrl_txt:
            if estado in ("ausentes_sc","en_curso") and da:
                ctrl_txt = f"A!!! ({fmt_dias(da)})"
            elif estado == "revisar":
                ctrl_txt = f"Rev: {fmt_dias(dd)}{sc}"
            elif estado == "faltan":
                ctrl_txt = f"Falt: {fmt_dias(df)}{sc}"
            elif estado == "mixto":
                ctrl_txt = f"Rev: {fmt_dias(dd)} · Falt: {fmt_dias(df)}{sc}"

        CTRL_COLORES = {
            "completado":  ("D4EDDA", "155724"),
            "liquidacion": ("E74C3C", "FFFFFF"),
            "revisar":     ("FFF3CD", "7D5A00"),
            "faltan":      ("F8D7DA", "721C24"),
            "mixto":       ("F8D7DA", "721C24"),
            "ausentes_sc": ("7B0000", "FFFFFF"),
        }
        c = ws.cell(row_i, ctrl_col, ctrl_txt)
        c.alignment = Alignment(horizontal="left"); c.font = Font(size=7)
        if estado in CTRL_COLORES:
            bg, fg = CTRL_COLORES[estado]
            c.fill = PatternFill("solid", fgColor=bg)
            c.font = Font(size=7, color=fg)
        elif estado in ("en_curso",) and da:
            c.fill = PatternFill("solid", fgColor="7B0000")
            c.font = Font(size=7, color="FFFFFF")

        # Días trabajados efectivos (extremo derecho, tras CONTROL)
        vt = (emp.get("totales") or {}).get("trabajados", 0) or 0
        c = ws.cell(row_i, trab_col, vt if vt != 0 else "")
        c.alignment = Alignment(horizontal="center"); c.font = Font(size=8, bold=True)

        ws.row_dimensions[row_i].height = 14

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    prefix = f"{nombre_empresa.replace(' ', '_')}_" if nombre_empresa else ""
    filename = f"{prefix}planilla_{meses_es[mes_n-1]}_{año_n}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Novedades CRUD ────────────────────────────────────────────────────────────
class NovedadIn(BaseModel):
    empleado_id: int
    fecha:       str
    bloque:      int = 0
    tipo:        str
    descripcion: Optional[str] = None
    reemplazante_id: Optional[int] = None   # solo CP: quién cubre al ausente
    sin_reemplazante: bool = False           # CP clásico: marcar presente sin reemplazante


def _reevaluar_cerrado(fecha: str, empleado_ids, respetar_correcciones: bool = True):
    """Reevalúa, en un mes cerrado, solo a estos empleados en esta fecha."""
    from sync.evaluador import evaluar_fecha
    for eid in sorted(e for e in empleado_ids if e is not None):
        try:
            evaluar_fecha(fecha, respetar_correcciones=respetar_correcciones,
                          solo_empleado_id=eid, aun_cerrado=True)
        except Exception:
            logger.exception("No se pudo reevaluar %s del %s (mes cerrado)", eid, fecha)


@router.post("/novedades", status_code=201)
def upsert_novedad(data: NovedadIn, user=Depends(require_permiso("asistencia", "corregir"))):
    if data.tipo not in LETRAS_VALIDAS:
        raise HTTPException(400, f"Tipo inválido. Válidos: {sorted(LETRAS_VALIDAS)}")
    if data.tipo == "@" and data.bloque not in (1, 2):
        raise HTTPException(400, "La aliviada (@) requiere bloque 1 o 2")
    if data.tipo == "CP" and not data.descripcion:
        raise HTTPException(400, "La compensación de presencia requiere una descripción")
    if data.tipo == "CO" and not data.descripcion:
        raise HTTPException(400, "El comentario requiere una descripción")
    # Poner una V, o pisar una V con otra novedad, es asignar/quitar vacaciones.
    with db_session() as conn:
        if data.tipo != "CO":
            check_no_es_correccion_propia(conn, user, [data.empleado_id])
        previa = conn.execute(
            "SELECT tipo FROM novedades WHERE empleado_id=? AND fecha=? AND bloque=?",
            (data.empleado_id, data.fecha, data.bloque)
        ).fetchone()
    if data.tipo == "V" or (previa and previa["tipo"] == "V"):
        check_asignar_vacaciones(user)
    if data.tipo == "CO":
        with db_session() as conn:
            existing = conn.execute(
                "SELECT tipo FROM novedades WHERE empleado_id=? AND fecha=? AND bloque=0",
                (data.empleado_id, data.fecha)
            ).fetchone()
            if existing and existing["tipo"] != "CO":
                raise HTTPException(400, "No se puede agregar comentario: ya hay una novedad registrada para ese día")
    if data.tipo == "V":
        # Mismo cálculo que la pantalla Vacaciones: si no, una V de diciembre
        # se validaba contra el período anterior.
        from api.vacaciones import periodo_vacaciones, saldo_vacaciones
        anio_periodo = periodo_vacaciones(data.fecha)
        dias_restan = saldo_vacaciones(data.empleado_id, anio_periodo,
                                       excluir=(data.fecha, data.bloque))["dias_restan"]
        nueva = 0.5 if data.bloque > 0 else 1.0
        if dias_restan < nueva:
            raise HTTPException(
                400, f"Sin días de vacaciones disponibles del período {anio_periodo}. "
                     f"Quedan {dias_restan:.1f} día(s).")
    # El reemplazante solo aplica al CP; para otros tipos queda en NULL.
    reemplazante = data.reemplazante_id if data.tipo == "CP" else None
    # CP exige reemplazante salvo que se marque explícitamente "sin reemplazante"
    # (uso clásico: el CP simplemente deja al empleado presente).
    if data.tipo == "CP" and reemplazante is None and not data.sin_reemplazante:
        raise HTTPException(400, "El CP requiere seleccionar un reemplazante o marcar 'sin reemplazante'")
    if reemplazante is not None and reemplazante == data.empleado_id:
        raise HTTPException(400, "El reemplazante no puede ser el mismo empleado")
    creado_por = user.get("email") or user.get("sub")
    from api.periodos_cerrados import check_novedades_editables, novedades_de, registrar_cambios
    with db_session() as conn:
        cerrado = check_novedades_editables(conn, data.fecha, data.fecha, user)
        antes = novedades_de(conn, data.empleado_id, data.fecha, data.fecha, data.bloque)
        previa_reemplazante = (conn.execute(
            "SELECT reemplazante_id FROM novedades WHERE empleado_id=? AND fecha=? AND bloque=?",
            (data.empleado_id, data.fecha, data.bloque)).fetchone() or {"reemplazante_id": None}
        )["reemplazante_id"] if cerrado else None
        if reemplazante is not None and not conn.execute(
            "SELECT 1 FROM empleados WHERE id=? AND activo=1", (reemplazante,)
        ).fetchone():
            raise HTTPException(400, "Reemplazante inválido")
        conn.execute(
            """INSERT INTO novedades (empleado_id, fecha, bloque, tipo, descripcion, creado_por, reemplazante_id)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(empleado_id, fecha, bloque)
               DO UPDATE SET tipo=excluded.tipo, descripcion=excluded.descripcion,
                             creado_por=excluded.creado_por, reemplazante_id=excluded.reemplazante_id,
                             creado_en=datetime('now','localtime')""",
            (data.empleado_id, data.fecha, data.bloque, data.tipo, data.descripcion, creado_por, reemplazante),
        )
        row = conn.execute(
            "SELECT * FROM novedades WHERE empleado_id=? AND fecha=? AND bloque=?",
            (data.empleado_id, data.fecha, data.bloque),
        ).fetchone()
        registrar_cambios(conn, user, data.empleado_id, antes,
                          novedades_de(conn, data.empleado_id, data.fecha, data.fecha, data.bloque))
    # Un CP afecta la evaluación del día: con reemplazante verifica cobertura (A y B),
    # sin reemplazante deja al empleado presente (clásico). En ambos casos reevaluar la fecha.
    # Con el mes cerrado la pantalla no puede reprocesar (el mes no se evalúa):
    # se reevalúa acá, cualquiera sea la novedad, y solo a los involucrados. El
    # resto del día ya se liquidó y no tiene por qué moverse.
    if cerrado:
        _reevaluar_cerrado(data.fecha, {data.empleado_id, reemplazante, previa_reemplazante})
    elif data.tipo == "CP":
        try:
            from sync.evaluador import evaluar_fecha
            evaluar_fecha(data.fecha, respetar_correcciones=True)
        except Exception:
            pass
    return dict(row)


@router.get("/novedades/historial")
def historial_novedades(empleado_id: int, fecha: str,
                        _user=Depends(require_permiso("asistencia", "ver"))):
    """Quién cambió las novedades de esa celda, cuándo, y qué había antes.

    anteriores: las novedades de la celda cargadas antes de que existiera el
    historial, con lo único que guardaban: el último que las tocó y una fecha
    (la de la primera carga, si después se pisaron)."""
    nombre = """COALESCE((SELECT u.nombre FROM usuarios u
                           WHERE lower(u.email) = lower({c}) LIMIT 1), {c})"""
    with db_session() as conn:
        cambios = conn.execute(
            f"""SELECT h.creado_en, h.bloque, h.antes, h.despues, h.mes_cerrado,
                       {nombre.format(c="h.usuario")} AS usuario
                  FROM novedades_historial h
                 WHERE h.empleado_id=? AND h.fecha=?
              ORDER BY h.id""", (empleado_id, fecha)).fetchall()
        anteriores = conn.execute(
            f"""SELECT n.creado_en, n.bloque, n.tipo, {nombre.format(c="n.creado_por")} AS usuario
                  FROM novedades n
                 WHERE n.empleado_id=? AND n.fecha=?
                   AND NOT EXISTS (SELECT 1 FROM novedades_historial h
                                    WHERE h.empleado_id=n.empleado_id AND h.fecha=n.fecha
                                      AND h.bloque=n.bloque)
              ORDER BY n.bloque""", (empleado_id, fecha)).fetchall()
    return {"cambios": [dict(r) for r in cambios], "anteriores": [dict(r) for r in anteriores]}


class NovedadRangoIn(BaseModel):
    empleado_id: int
    fecha_desde: str
    fecha_hasta: str
    bloque:      int = 0


# Ruta estática antes que la parametrizada para evitar que {nov_id} la capture
@router.post("/novedades/borrar-rango", status_code=200)
def eliminar_novedades_rango(data: NovedadRangoIn, _user=Depends(require_permiso("asistencia", "corregir"))):
    if data.fecha_hasta < data.fecha_desde:
        raise HTTPException(400, "fecha_hasta debe ser >= fecha_desde")
    from api.periodos_cerrados import check_novedades_editables, novedades_de, registrar_cambios
    with db_session() as conn:
        cerrado = check_novedades_editables(conn, data.fecha_desde, data.fecha_hasta, _user)
        tipos_afectados = {
            r["tipo"] for r in conn.execute(
                "SELECT DISTINCT tipo FROM novedades WHERE empleado_id=? AND fecha>=? AND fecha<=? AND bloque=?",
                (data.empleado_id, data.fecha_desde, data.fecha_hasta, data.bloque),
            ).fetchall()
        }
        if tipos_afectados - {"CO"}:
            check_no_es_correccion_propia(conn, _user, [data.empleado_id])
        if "V" in tipos_afectados:
            check_asignar_vacaciones(_user)
        antes = novedades_de(conn, data.empleado_id, data.fecha_desde, data.fecha_hasta, data.bloque)
        conn.execute(
            """DELETE FROM novedades
               WHERE empleado_id=? AND fecha>=? AND fecha<=? AND bloque=?""",
            (data.empleado_id, data.fecha_desde, data.fecha_hasta, data.bloque),
        )
        registrar_cambios(conn, _user, data.empleado_id, antes, {})
    if cerrado:
        for fecha in sorted({f for f, _b in antes}):
            _reevaluar_cerrado(fecha, {data.empleado_id}, respetar_correcciones=False)
    if tipos_afectados & {"CP", "NF"}:
        try:
            from sync.evaluador import evaluar_rango
            evaluar_rango(data.fecha_desde, data.fecha_hasta, respetar_correcciones=False)
        except Exception:
            pass
    return {"ok": True}


@router.delete("/novedades/{nov_id}")
def eliminar_novedad(nov_id: int, _user=Depends(require_permiso("asistencia", "corregir"))):
    from api.periodos_cerrados import check_novedades_editables, novedades_de, registrar_cambios
    with db_session() as conn:
        row = conn.execute("SELECT id, fecha, bloque, tipo, empleado_id FROM novedades WHERE id=?", (nov_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Novedad no encontrada")
        if row["tipo"] != "CO":
            check_no_es_correccion_propia(conn, _user, [row["empleado_id"]])
        if row["tipo"] == "V":
            check_asignar_vacaciones(_user)
        cerrado = check_novedades_editables(conn, row["fecha"], row["fecha"], _user)
        antes = novedades_de(conn, row["empleado_id"], row["fecha"], row["fecha"], row["bloque"])
        conn.execute("DELETE FROM novedades WHERE id=?", (nov_id,))
        registrar_cambios(conn, _user, row["empleado_id"], antes, {})
        tipo, fecha, empleado_id = row["tipo"], row["fecha"], row["empleado_id"]
    if cerrado:
        _reevaluar_cerrado(fecha, {empleado_id}, respetar_correcciones=False)
    elif tipo in ("CP", "NF"):
        try:
            from sync.evaluador import evaluar_fecha
            evaluar_fecha(fecha, respetar_correcciones=False, solo_empleado_id=empleado_id)
        except Exception:
            pass
    return {"ok": True}


# ── Saldo francos (TRANSPORTE carry-forward) ──────────────────────────────────
@router.put("/saldo_francos/{empleado_id}/{mes}")
def set_saldo_francos(empleado_id: int, mes: str, body: dict, _user=Depends(require_permiso("asistencia", "corregir"))):
    saldo = float(body.get("saldo", 0))
    from api.periodos_cerrados import check_periodo_abierto
    with db_session() as conn:
        check_no_es_correccion_propia(conn, _user, [empleado_id])
        check_periodo_abierto(conn, f"{_mes_siguiente(mes)}-01")  # ver francos.upsert_saldo_inicial
        conn.execute(
            """INSERT INTO saldo_francos (empleado_id, mes, saldo) VALUES (?,?,?)
               ON CONFLICT(empleado_id, mes) DO UPDATE SET saldo=excluded.saldo""",
            (empleado_id, mes, saldo),
        )
    return {"ok": True}


# ── Orden de planilla ─────────────────────────────────────────────────────────
class OrdenItem(BaseModel):
    empleado_id: Optional[int] = None
    etiqueta:    Optional[str] = None


@router.get("/orden/{grupo}")
def get_orden(grupo: str, mes: str | None = None, _user=Depends(require_permiso("asistencia", "ver"))):
    if grupo not in ("TM", "TN", "CO"):
        raise HTTPException(400, "Grupo inválido")
    with db_session() as conn:
        rows = conn.execute(
            "SELECT id, posicion, empleado_id, etiqueta FROM planilla_orden "
            "WHERE grupo=? ORDER BY posicion",
            (grupo,),
        ).fetchall()

        if mes:
            try:
                from datetime import date
                y, m = map(int, mes.split("-"))
                import calendar
                f0 = f"{y}-{m:02d}-01"
                f1 = f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"
            except Exception:
                return [dict(r) for r in rows]

            # Determinar grupo real de cada empleado para ese mes. Mismo criterio
            # que la planilla (_asistencia_datos): horario más frecuente del mes,
            # y el override manual por encima. Si acá difiere, el empleado cae al
            # final de su pestaña y un "Guardar orden" le borra la posición.
            emp_grupo = conn.execute("""
                WITH freq AS (
                    SELECT p.empleado_id,
                           h.tipo, t.nombre AS turno_nombre,
                           COUNT(*) AS cnt,
                           ROW_NUMBER() OVER (
                               PARTITION BY p.empleado_id ORDER BY COUNT(*) DESC
                           ) AS rn
                    FROM planificacion p
                    JOIN horarios h ON h.id = p.horario_id
                    LEFT JOIN turnos t ON t.id = h.turno_id
                    WHERE p.fecha >= ? AND p.fecha <= ? AND p.horario_id IS NOT NULL
                    GROUP BY p.empleado_id, h.tipo, t.nombre
                )
                SELECT empleado_id,
                    CASE
                        WHEN tipo = 'cortado' THEN 'CO'
                        WHEN lower(COALESCE(turno_nombre,'')) LIKE '%noche%'
                          OR lower(COALESCE(turno_nombre,'')) LIKE '%madrugada%' THEN 'TN'
                        ELSE 'TM'
                    END AS grupo
                FROM freq WHERE rn = 1
            """, (f0, f1)).fetchall()
            grupo_por_emp = {r["empleado_id"]: r["grupo"] for r in emp_grupo}
            grupo_por_emp.update({
                r["empleado_id"]: r["grupo"] for r in conn.execute(
                    "SELECT empleado_id, grupo FROM planilla_grupo_override WHERE mes=?",
                    (mes,)
                ).fetchall()
            })
            ids_del_grupo = {e for e, g in grupo_por_emp.items() if g == grupo}

            rows = [r for r in rows
                    if r["empleado_id"] is None or r["empleado_id"] in ids_del_grupo]

    return [dict(r) for r in rows]


@router.post("/orden/{grupo}", status_code=200)
def set_orden(grupo: str, items: list[OrdenItem], _user=Depends(require_permiso("asistencia", "editar"))):
    if grupo not in ("TM", "TN", "CO"):
        raise HTTPException(400, "Grupo inválido")
    with db_session() as conn:
        conn.execute("DELETE FROM planilla_orden WHERE grupo=?", (grupo,))
        for pos, item in enumerate(items):
            conn.execute(
                "INSERT INTO planilla_orden (grupo, posicion, empleado_id, etiqueta) VALUES (?,?,?,?)",
                (grupo, pos, item.empleado_id, item.etiqueta),
            )
    return {"ok": True}


# ── Override de grupo (mes de transición de turno) ─────────────────────────────
class GrupoOverrideIn(BaseModel):
    empleado_id: int
    mes:         str            # 'YYYY-MM'
    grupo:       str            # TM | TN | CO


def _validar_mes(mes: str) -> tuple[str, str]:
    """Valida 'YYYY-MM' y devuelve (mes normalizado, primer día del mes).

    Normalizar importa: la planilla busca el override por 'YYYY-MM' con el mes
    en dos dígitos, así que guardar '2026-8' lo volvería invisible.
    """
    try:
        d = date(int(mes[:4]), int(mes[5:7]), 1)
    except Exception:
        raise HTTPException(400, "Formato de mes inválido (YYYY-MM)")
    return f"{d.year:04d}-{d.month:02d}", d.isoformat()


@router.put("/grupo-override", status_code=200)
def set_grupo_override(data: GrupoOverrideIn, user=Depends(require_permiso("asistencia", "editar"))):
    """Fuerza el grupo de un empleado para un mes puntual.

    Sólo aplica al mes indicado: al mes siguiente vuelve a mandar la frecuencia,
    así que no queda estado que alguien deba acordarse de limpiar.
    """
    if data.grupo not in ("TM", "TN", "CO"):
        raise HTTPException(400, "Grupo inválido (TM, TN o CO)")
    mes, primer_dia = _validar_mes(data.mes)
    uid = user.get("sub")
    uid = int(uid) if str(uid or "").isdigit() else None
    from api.periodos_cerrados import check_periodo_abierto
    with db_session() as conn:
        check_periodo_abierto(conn, primer_dia)
        if not conn.execute(
            "SELECT 1 FROM empleados WHERE id=?", (data.empleado_id,)
        ).fetchone():
            raise HTTPException(404, "Empleado inexistente")
        conn.execute(
            """INSERT INTO planilla_grupo_override (empleado_id, mes, grupo, creado_por)
               VALUES (?,?,?,?)
               ON CONFLICT(empleado_id, mes)
               DO UPDATE SET grupo=excluded.grupo, creado_por=excluded.creado_por,
                             creado_en=datetime('now','localtime')""",
            (data.empleado_id, mes, data.grupo, uid),
        )
    return {"ok": True, "grupo": data.grupo}


@router.delete("/grupo-override", status_code=200)
def del_grupo_override(
    empleado_id: int = Query(...),
    mes: str = Query(...),
    _user=Depends(require_permiso("asistencia", "editar")),
):
    """Quita el override y devuelve al empleado al cálculo por frecuencia."""
    mes_norm, primer_dia = _validar_mes(mes)
    from api.periodos_cerrados import check_periodo_abierto
    with db_session() as conn:
        check_periodo_abierto(conn, primer_dia)
        conn.execute(
            "DELETE FROM planilla_grupo_override WHERE empleado_id=? AND mes=?",
            (empleado_id, mes_norm),
        )
    return {"ok": True}
