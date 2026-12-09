"""Premios y bajas: el que se dio de baja sale de los premios abiertos.

Lo que se fija acá (decisión de 2026-12, caso Albornoz en Happening):
- Dado de baja, no aparece en la lista de un período de premios abierto, aunque
  su fila se haya generado cuando todavía trabajaba y aunque haya trabajado el
  mes completo.
- Una baja adelantada (egreso futuro) sigue apareciendo hasta la víspera.
- Al regenerar, la fila del que se fue se borra.
- Un período de premios cerrado no cambia: muestra a quién se le pagó.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _base import preparar, token_sistema

DB = preparar()

import sqlite3
from datetime import date, timedelta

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
cli = TestClient(main.app)
cli.cookies.set("session", token_sistema()[0])

ABIERTO, CERRADO = "2027-01", "2026-06"
con.execute("DELETE FROM premios_periodos_cerrados WHERE anio=2027 AND mes=1")
con.execute("INSERT OR IGNORE INTO premios_periodos_cerrados (anio, mes) VALUES (2026, 6)")
con.execute("DELETE FROM premios_periodos_reabiertos WHERE (anio=2027 AND mes=1) OR (anio=2026 AND mes=6)")

# Un empleado activo con cargo que aplica premio y antigüedad de sobra.
emp = con.execute(
    """SELECT e.id FROM empleados e JOIN cargos c ON c.id = e.cargo_id
        WHERE e.activo = 1 AND e.tipo != 'acceso' AND c.aplica_premio = 1
          AND e.fecha_ingreso IS NOT NULL AND e.fecha_ingreso != '' AND e.fecha_ingreso < '2026-01-01'
        ORDER BY e.id LIMIT 1""").fetchone()[0]
for periodo in (ABIERTO, CERRADO):
    con.execute("DELETE FROM premios_evaluacion WHERE empleado_id=? AND periodo=?", (emp, periodo))
    con.execute("INSERT INTO premios_evaluacion (empleado_id, periodo) VALUES (?, ?)", (emp, periodo))
con.commit()

hoy = date.today()


def baja(egreso):
    con.execute("UPDATE empleados SET activo=0, fecha_egreso=? WHERE id=?", (str(egreso), emp))
    con.commit()


def figura(periodo):
    r = cli.get(f"/api/premios/{periodo}")
    return emp in {x["empleado_id"] for x in r.json()}


chequear("activo: figura en el período abierto", figura(ABIERTO))

baja(hoy - timedelta(days=6))
chequear("dado de baja: no figura en el período abierto", not figura(ABIERTO))
chequear("en el período cerrado sigue figurando", figura(CERRADO))

baja(hoy + timedelta(days=10))
chequear("baja adelantada: figura hasta la víspera del egreso", figura(ABIERTO))
baja(hoy)
chequear("el día del egreso ya no figura", not figura(ABIERTO))

r = cli.post(f"/api/premios/{ABIERTO}/generar")
chequear("regenerar funciona", r.status_code == 200, r.text)
chequear("y borra la fila del que se fue",
         con.execute("SELECT COUNT(*) FROM premios_evaluacion WHERE empleado_id=? AND periodo=?",
                     (emp, ABIERTO)).fetchone()[0] == 0)
r = cli.get(f"/api/premios/{ABIERTO}/diagnostico")
chequear("el diagnóstico responde", r.status_code == 200, r.text)

con.close()
print(f"\n{'=' * 52}\n  {ok} pasaron, {fallos} fallaron\n{'=' * 52}")
raise SystemExit(1 if fallos else 0)
