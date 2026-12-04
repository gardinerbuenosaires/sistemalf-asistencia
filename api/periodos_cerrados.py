from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth.core import require_permiso, get_current_user, verify_password
from db.database import db_session

router = APIRouter(prefix="/api/periodos-cerrados", tags=["periodos"])


# ── Helpers importables desde otros módulos ───────────────────────────────────

def es_periodo_cerrado(conn, anio: int, mes: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM periodos_cerrados WHERE anio=? AND mes=?", (anio, mes)
    ).fetchone() is not None


def check_periodo_abierto(conn, fecha_str: str):
    """Lanza HTTPException 409 si el período que contiene fecha_str está cerrado."""
    d = date.fromisoformat(fecha_str)
    if es_periodo_cerrado(conn, d.year, d.month):
        raise HTTPException(
            409,
            f"El período {d.year}-{d.month:02d} está cerrado y no puede modificarse"
        )


def check_rango_abierto(conn, fecha_desde: str, fecha_hasta: str):
    """Verifica todos los meses en un rango de fechas."""
    d = date.fromisoformat(fecha_desde)
    d_end = date.fromisoformat(fecha_hasta)
    cur = date(d.year, d.month, 1)
    while cur <= d_end:
        if es_periodo_cerrado(conn, cur.year, cur.month):
            raise HTTPException(
                409,
                f"El período {cur.year}-{cur.month:02d} está cerrado y no puede modificarse"
            )
        cur = date(cur.year + (cur.month // 12), (cur.month % 12) + 1, 1)


def puede_corregir_cerrado(user: dict) -> bool:
    from auth.core import tiene_permiso
    return tiene_permiso(user.get("rol_id") or 0, "periodos", "corregir_cerrado")


def check_novedades_editables(conn, fecha_desde: str, fecha_hasta: str, user: dict) -> bool:
    """Las novedades de la planilla, con el mes cerrado, las cambia solo quien
    tiene periodos:corregir_cerrado (la contadora). Lanza 409 para el resto,
    igual que check_rango_abierto. Devuelve True si el rango toca un mes
    cerrado (registrar_cambios lo marca)."""
    try:
        check_rango_abierto(conn, fecha_desde, fecha_hasta)
        return False
    except HTTPException:
        if puede_corregir_cerrado(user):
            return True
        raise


def _novedad_txt(row) -> str | None:
    if not row:
        return None
    return f"{row['tipo']} — {row['descripcion']}" if row["descripcion"] else row["tipo"]


def novedades_de(conn, empleado_id: int, fecha_desde: str, fecha_hasta: str, bloque: int | None = None) -> dict:
    """{(fecha, bloque): texto} de lo que hay, para registrar el antes."""
    sql = ("SELECT fecha, bloque, tipo, descripcion FROM novedades "
           "WHERE empleado_id=? AND fecha>=? AND fecha<=?")
    params = [empleado_id, fecha_desde, fecha_hasta]
    if bloque is not None:
        sql += " AND bloque=?"
        params.append(bloque)
    return {(r["fecha"], r["bloque"]): _novedad_txt(r) for r in conn.execute(sql, params)}


def registrar_cambios(conn, user: dict, empleado_id: int, antes: dict, despues: dict):
    """Anota en novedades_historial cada celda que cambió. Si el mes está
    cerrado lo marca, y descarta el FD − FT guardado de ese mes: el saldo de
    francos de los meses siguientes se recalcula con lo nuevo."""
    usuario = user.get("email") or str(user.get("sub") or "")
    cerrados = set()
    for clave in sorted(set(antes) | set(despues)):
        fecha, bloque = clave
        a, d = antes.get(clave), despues.get(clave)
        if a == d:
            continue
        d_ = date.fromisoformat(fecha)
        cerrado = es_periodo_cerrado(conn, d_.year, d_.month)
        conn.execute(
            "INSERT INTO novedades_historial (usuario, empleado_id, fecha, bloque, antes, despues, mes_cerrado) "
            "VALUES (?,?,?,?,?,?,?)", (usuario, empleado_id, fecha, bloque, a, d, int(cerrado)))
        if cerrado:
            cerrados.add((d_.year, d_.month))
    for anio, mes in cerrados:
        _olvidar_movimiento_francos(conn, anio, mes)


def _olvidar_movimiento_francos(conn, anio: int, mes: int):
    """Descarta el FD − FT guardado del mes: abierto puede cambiar, y al cerrarse
    se vuelve a calcular con lo que haya quedado (ver _movimiento_francos)."""
    conn.execute("DELETE FROM francos_movimiento WHERE mes=?", (f"{anio}-{mes:02d}",))


# ── Endpoints ─────────────────────────────────────────────────────────────────

class PeriodoIn(BaseModel):
    anio: int
    mes:  int

class ReabrirIn(BaseModel):
    password: str


@router.get("")
def listar(_user=Depends(require_permiso("periodos", "ver"))):
    with db_session() as conn:
        rows = conn.execute(
            "SELECT pc.*, COALESCE(u.nombre, 'Automático') as cerrado_por_nombre "
            "FROM periodos_cerrados pc "
            "LEFT JOIN usuarios u ON u.id = pc.cerrado_por "
            "ORDER BY pc.anio DESC, pc.mes DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/{anio}/{mes}")
def get_periodo(anio: int, mes: int, _user=Depends(require_permiso("periodos", "ver"))):
    with db_session() as conn:
        row = conn.execute(
            "SELECT pc.*, COALESCE(u.nombre, 'Automático') as cerrado_por_nombre "
            "FROM periodos_cerrados pc "
            "LEFT JOIN usuarios u ON u.id = pc.cerrado_por "
            "WHERE pc.anio=? AND pc.mes=?",
            (anio, mes)
        ).fetchone()
    if not row:
        return {"cerrado": False}
    return {**dict(row), "cerrado": True}


@router.post("", status_code=201)
def cerrar_periodo(data: PeriodoIn, user=Depends(require_permiso("periodos", "cerrar"))):
    if data.mes < 1 or data.mes > 12:
        raise HTTPException(400, "Mes inválido")
    hoy = date.today()
    if data.anio > hoy.year or (data.anio == hoy.year and data.mes >= hoy.month):
        raise HTTPException(400, "Solo se pueden cerrar períodos anteriores al mes actual")
    with db_session() as conn:
        if es_periodo_cerrado(conn, data.anio, data.mes):
            raise HTTPException(409, "El período ya está cerrado")
        conn.execute(
            "INSERT INTO periodos_cerrados (anio, mes, cerrado_por) VALUES (?,?,?)",
            (data.anio, data.mes, int(user["sub"]))
        )
        conn.execute("DELETE FROM periodos_reabiertos WHERE anio=? AND mes=?", (data.anio, data.mes))
        _olvidar_movimiento_francos(conn, data.anio, data.mes)
    return {"ok": True}


@router.delete("/{anio}/{mes}")
def reabrir_periodo(anio: int, mes: int, data: ReabrirIn,
                   user=Depends(require_permiso("periodos", "reabrir"))):
    with db_session() as conn:
        u = conn.execute(
            "SELECT password_hash FROM usuarios WHERE id=?", (int(user["sub"]),)
        ).fetchone()
        if not u or not verify_password(data.password, u["password_hash"]):
            raise HTTPException(400, "Contraseña incorrecta")
        if not es_periodo_cerrado(conn, anio, mes):
            raise HTTPException(404, "El período no está cerrado")
        conn.execute(
            "DELETE FROM periodos_cerrados WHERE anio=? AND mes=?", (anio, mes)
        )
        # Para que el cierre automático no lo vuelva a cerrar mientras se corrige.
        conn.execute(
            "INSERT OR REPLACE INTO periodos_reabiertos (anio, mes, reabierto_por) VALUES (?,?,?)",
            (anio, mes, int(user["sub"]))
        )
        _olvidar_movimiento_francos(conn, anio, mes)
    return {"ok": True}
