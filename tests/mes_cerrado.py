"""Mes cerrado: desde el cierre solo la contadora cambia novedades.

Lo que se fija acá:
- Con el mes cerrado, quien corrige la planilla pero no tiene
  periodos:corregir_cerrado no pone, no cambia y no borra novedades (409).
- Con el permiso sí, sin reabrir el mes, y cada cambio queda registrado en
  novedades_historial, marcado como hecho con el mes cerrado.
- Ese cambio descarta el FD − FT guardado del mes, para que el saldo de francos
  de los meses siguientes se recalcule.
- Con el mes cerrado, el día se reevalúa solo para el empleado tocado.
- El permiso no abre las fichadas de un mes cerrado.
- En un mes abierto, nada se registra: no es una corrección tardía.
- El cierre automático corre a las 6, no a la 1: la última noche se evalúa antes.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _base import preparar

DB = preparar()

import sqlite3
from datetime import date, datetime

from auth.core import create_token, invalidar_cache, tiene_permiso, MODULO_ACCIONES

from fastapi.testclient import TestClient
import main

ok = fallos = 0


def chequear(desc, cond, extra=""):
    global ok, fallos
    if cond:
        ok += 1
        print(f"  OK   {desc}")
    else:
        fallos += 1
        print(f"  FALLA {desc}  {extra}")


con = sqlite3.connect(DB)
con.row_factory = sqlite3.Row

CERRADO, ABIERTO = "2026-10-14", "2026-12-02"
con.execute("INSERT OR IGNORE INTO periodos_cerrados (anio, mes) VALUES (2026, 10)")
con.execute("DELETE FROM periodos_cerrados WHERE anio=2026 AND mes=12")

# Un empleado con resultado ese día y sin novedades, para que lo único que cambie sea lo nuestro.
emp = con.execute(
    """SELECT r.empleado_id FROM resultados_dia r JOIN empleados e ON e.id = r.empleado_id
        WHERE r.fecha = ? AND e.activo = 1 AND r.horario_id IS NOT NULL AND r.es_franco = 0
          AND NOT EXISTS (SELECT 1 FROM novedades n WHERE n.empleado_id = r.empleado_id
                           AND n.fecha >= '2026-10-01' AND n.fecha <= '2026-12-31')
        ORDER BY r.empleado_id LIMIT 1""", (CERRADO,)).fetchone()[0]


def rol(nombre, permisos):
    rid = con.execute("INSERT INTO roles (nombre, descripcion, nivel) VALUES (?, '', 1)", (nombre,)).lastrowid
    for m, a in permisos:
        con.execute("INSERT INTO permisos (rol_id, modulo, accion) VALUES (?,?,?)", (rid, m, a))
    return rid


BASE = [("asistencia", "ver"), ("asistencia", "corregir"), ("asistencia", "fichaje_manual"),
        ("vacaciones", "asignar")]
rid_enc = rol("PruebaEncargado", BASE)
rid_cont = rol("PruebaContadora", BASE + [("periodos", "corregir_cerrado")])
# Un FD − FT guardado del mes cerrado, para ver que se descarta.
con.execute("INSERT OR REPLACE INTO francos_movimiento (empleado_id, mes, movimiento) VALUES (?, '2026-10', 0)", (emp,))
con.commit()
invalidar_cache()

cli = TestClient(main.app)


def como(rid, email):
    cli.cookies.clear()
    cli.cookies.set("session", create_token(1, email, rid, email))


def nov(tipo, fecha=CERRADO, desc=None):
    return cli.post("/api/asistencia/novedades",
                    json={"empleado_id": emp, "fecha": fecha, "bloque": 0, "tipo": tipo, "descripcion": desc})


def registro():
    return [dict(r) for r in con.execute(
        "SELECT usuario, fecha, antes, despues FROM novedades_historial WHERE empleado_id=? AND mes_cerrado=1 ORDER BY id",
        (emp,))]


def nov_id(fecha=CERRADO):
    r = con.execute("SELECT id FROM novedades WHERE empleado_id=? AND fecha=? AND bloque=0", (emp, fecha)).fetchone()
    return r[0] if r else None


print("El permiso existe")
chequear("periodos tiene corregir_cerrado", "corregir_cerrado" in MODULO_ACCIONES["periodos"])
rid_sis = con.execute("SELECT id FROM roles WHERE nombre='Sistema'").fetchone()
chequear("Sistema lo recibe solo", rid_sis is not None and tiene_permiso(rid_sis[0], "periodos", "corregir_cerrado"))

print("Sin el permiso, con el mes cerrado")
como(rid_enc, "encargado@prueba")
r = nov("NF")
chequear("no pone una novedad (409)", r.status_code == 409, r.status_code)
con.execute("INSERT INTO novedades (empleado_id, fecha, bloque, tipo, creado_por) VALUES (?, ?, 0, 'E', 'antes')",
            (emp, CERRADO))
con.commit()
chequear("no la cambia", nov("NF").status_code == 409)
chequear("no la borra", cli.delete(f"/api/asistencia/novedades/{nov_id()}").status_code == 409)
chequear("no la borra en un rango", cli.post("/api/asistencia/novedades/borrar-rango", json={
    "empleado_id": emp, "fecha_desde": CERRADO, "fecha_hasta": CERRADO}).status_code == 409)
chequear("sigue la E", con.execute("SELECT tipo FROM novedades WHERE id=?", (nov_id(),)).fetchone()[0] == "E")
chequear("no quedó nada registrado", registro() == [])
r = nov("NF", ABIERTO)
chequear("en el mes abierto sí carga", r.status_code == 201, r.text)

print("Con el permiso, con el mes cerrado")
como(rid_cont, "borsi@prueba")
r = nov("NF")
chequear("cambia la E por NF sin reabrir", r.status_code == 201, r.text)
chequear("el mes sigue cerrado",
         con.execute("SELECT 1 FROM periodos_cerrados WHERE anio=2026 AND mes=10").fetchone() is not None)
reg = registro()
chequear("queda registrado quién y qué había",
         reg == [{"usuario": "borsi@prueba", "fecha": CERRADO, "antes": "E", "despues": "NF"}], reg)
chequear("se descarta el FD-FT guardado del mes",
         con.execute("SELECT COUNT(*) FROM francos_movimiento WHERE empleado_id=? AND mes='2026-10'",
                     (emp,)).fetchone()[0] == 0)
r = cli.post("/api/asistencia/novedades", json={"empleado_id": emp, "fecha": CERRADO, "bloque": 0,
                                               "tipo": "CP", "descripcion": "cubrió", "sin_reemplazante": True})
chequear("pone un CP con texto", r.status_code == 201, r.text)
r = nov("CO", desc="nota")
# Un CO sobre una novedad existente se rechaza por la regla de siempre, no por el mes.
chequear("las reglas de siempre siguen valiendo (CO sobre novedad: 400)", r.status_code == 400, r.status_code)
chequear("borra la novedad", cli.delete(f"/api/asistencia/novedades/{nov_id()}").status_code == 200)
reg = registro()
chequear("el borrado queda registrado con lo que había", reg[-1]["despues"] is None and reg[-1]["antes"] is not None, reg)
nov("L")
r = cli.post("/api/asistencia/novedades/borrar-rango", json={
    "empleado_id": emp, "fecha_desde": CERRADO, "fecha_hasta": CERRADO})
chequear("borra en un rango", r.status_code == 200, r.text)
chequear("el rango queda registrado", registro()[-1] == {
    "usuario": "borsi@prueba", "fecha": CERRADO, "antes": "L", "despues": None}, registro()[-1])
r = cli.post("/api/fichajes", json={"empleado_id": emp, "timestamp": f"{CERRADO} 09:00:00"})
chequear("las fichadas del mes cerrado siguen bloqueadas", r.status_code == 409, r.status_code)
antes = len(registro())
chequear("en el mes abierto carga", nov("E", ABIERTO).status_code == 201)
chequear("y eso no se marca como corrección con el mes cerrado", len(registro()) == antes)

print("Historial de cualquier mes")
h = cli.get(f"/api/asistencia/novedades/historial?empleado_id={emp}&fecha={ABIERTO}").json()["cambios"]
chequear("en el mes abierto también queda quién y qué había",
         [(x["antes"], x["despues"], x["mes_cerrado"]) for x in h] == [(None, "NF", 0), ("NF", "E", 0)], h)
chequear("con fecha y hora", all(len(x["creado_en"]) == 19 for x in h), h)
fila = con.execute("SELECT creado_por, creado_en FROM novedades WHERE empleado_id=? AND fecha=?",
                   (emp, ABIERTO)).fetchone()
chequear("pisar una novedad actualiza también la fecha, no solo el autor",
         fila["creado_por"] == "borsi@prueba" and fila["creado_en"] == h[-1]["creado_en"], dict(fila))
h = cli.get(f"/api/asistencia/novedades/historial?empleado_id={emp}&fecha={CERRADO}").json()["cambios"]
chequear("en el mes cerrado lo muestra marcado", h and all(x["mes_cerrado"] == 1 for x in h[-4:]), h)

print("Novedades de antes del historial")
VIEJA = "2026-12-03"
con.execute("INSERT OR REPLACE INTO novedades (empleado_id, fecha, bloque, tipo, creado_por, creado_en) "
            "VALUES (?, ?, 0, 'NF', 'lucila@prueba', '2026-12-01 18:02:14')", (emp, VIEJA))
con.commit()
d = cli.get(f"/api/asistencia/novedades/historial?empleado_id={emp}&fecha={VIEJA}").json()
chequear("sin historial, muestra quién y cuándo según la novedad",
         d["cambios"] == [] and [(x["tipo"], x["creado_en"], x["usuario"]) for x in d["anteriores"]]
         == [("NF", "2026-12-01 18:02:14", "lucila@prueba")], d)
como(rid_cont, "borsi@prueba")
nov("E", VIEJA)
d = cli.get(f"/api/asistencia/novedades/historial?empleado_id={emp}&fecha={VIEJA}").json()
chequear("apenas se cambia, pasa al historial y deja de figurar como anterior",
         d["anteriores"] == [] and [(x["antes"], x["despues"]) for x in d["cambios"]] == [("NF", "E")], d)

print("Reevaluación con el mes cerrado")
from sync.evaluador import evaluar_fecha
chequear("sin aun_cerrado no evalúa nada", evaluar_fecha(CERRADO, solo_empleado_id=emp)["evaluados"] == 0)
chequear("aun_cerrado sin un empleado tampoco: el resto del día no se toca",
         evaluar_fecha(CERRADO, aun_cerrado=True)["evaluados"] == 0)
chequear("aun_cerrado con el empleado lo evalúa",
         evaluar_fecha(CERRADO, solo_empleado_id=emp, aun_cerrado=True)["evaluados"] == 1)

print("Cierre automático a las 6")
import sync.scheduler as sch


def cierre_a_las(hora, dia=1, reabierto=False):
    class _Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, dia, hora, 5)
    original, sch.datetime = sch.datetime, _Reloj
    sch._mes_ultimo_cierre_auto = None
    con.execute("UPDATE configuracion SET valor='1' WHERE clave='dia_cierre_periodo'")
    con.execute("DELETE FROM periodos_cerrados WHERE anio=2026 AND mes=12")
    con.execute("DELETE FROM periodos_reabiertos WHERE anio=2026 AND mes=12")
    if reabierto:
        con.execute("INSERT INTO periodos_reabiertos (anio, mes) VALUES (2026, 12)")
    con.commit()
    try:
        sch._cerrar_periodo_auto()
    finally:
        sch.datetime = original
    return con.execute("SELECT 1 FROM periodos_cerrados WHERE anio=2026 AND mes=12").fetchone() is not None


chequear("el día 1 a la 1 no cierra: falta evaluar la última noche", not cierre_a_las(1))
chequear("el día 1 a las 6 cierra diciembre", cierre_a_las(6))
chequear("si a las 6 estaba apagada, cierra cuando vuelve (día 1 a las 10)", cierre_a_las(10))
chequear("o días después (día 4)", cierre_a_las(9, dia=4))
chequear("un mes reabierto a mano no lo vuelve a cerrar", not cierre_a_las(10, reabierto=True))

print("Reabrir y cerrar a mano")
rid_sis = rid_sis[0]
uid_sis = con.execute("SELECT id FROM usuarios WHERE rol_id=? AND activo=1 ORDER BY id LIMIT 1", (rid_sis,)).fetchone()[0]
from auth.core import hash_password
con.execute("UPDATE usuarios SET password_hash=? WHERE id=?", (hash_password("clave"), uid_sis))
con.execute("DELETE FROM periodos_reabiertos")
con.commit()
cli.cookies.clear()
cli.cookies.set("session", create_token(uid_sis, "sistema", rid_sis, "Sistema"))
r = cli.request("DELETE", "/api/periodos-cerrados/2026/10", json={"password": "clave"})
chequear("reabre octubre", r.status_code == 200, r.text)
chequear("queda anotado como reabierto a mano",
         con.execute("SELECT 1 FROM periodos_reabiertos WHERE anio=2026 AND mes=10").fetchone() is not None)
r = cli.post("/api/periodos-cerrados", json={"anio": 2026, "mes": 10})
chequear("lo vuelve a cerrar", r.status_code in (200, 201), r.text)
chequear("y deja de figurar como reabierto",
         con.execute("SELECT 1 FROM periodos_reabiertos WHERE anio=2026 AND mes=10").fetchone() is None)

con.close()
print(f"\n{'=' * 52}\n  {ok} pasaron, {fallos} fallaron\n{'=' * 52}")
raise SystemExit(1 if fallos else 0)
