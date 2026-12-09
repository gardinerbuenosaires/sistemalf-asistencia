"""Cierre automático de bajas en la revisión nocturna, con 48 horas de espera.

Lo que se fija acá:
- La primera noche que encuentra una baja fuera de todos los equipos no la
  cierra: la anota y avisa que se cierra sola en 1 o 2 días.
- Pasadas las 48 horas desde esa primera noche, la cierra: olvida las huellas,
  suelta el número y deja constancia en accesos_operaciones.
- Si la reactivan mientras espera, no pasa nada y la cuenta se borra.
- Al que sigue cargado en un equipo o fichó después del egreso no lo toca, y si
  estaba contando, vuelve a empezar.
- Con un equipo sin leer no cierra a nadie ni empieza a contar a nadie nuevo.
- El informe: las que esperan no cuentan como «sin cerrar» en rojo.
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _base import preparar

DB = preparar()

import sqlite3
from datetime import datetime, timedelta

from sync import cierre_baja as cb
from sync import revision

ok = fallos = 0


def chequear(desc, cond, extra=""):
    global ok, fallos
    if cond:
        ok += 1
        print(f"  OK   {desc}")
    else:
        fallos += 1
        print(f"  FALLA {desc}  {extra}")


c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row
for i, nombre in enumerate(("Puerta prueba", "Fichaje prueba")):
    c.execute("""INSERT INTO dispositivos (nombre, ip, puerto, protocolo, activo, es_acceso, cuenta_asistencia)
                 VALUES (?, ?, 4370, 'pull', 1, ?, ?)""", (nombre, f"10.9.9.{i + 1}", int(i == 0), int(i == 1)))
# Que las únicas bajas pendientes sean las de la prueba.
c.execute("UPDATE empleados SET user_id=NULL WHERE activo=0")
c.execute("DELETE FROM huellas")
c.execute("DELETE FROM bajas_auto_cierre")
A, B, C = [r[0] for r in c.execute(
    "SELECT id FROM empleados WHERE activo=1 ORDER BY id LIMIT 3").fetchall()]
for eid, num in ((A, "9101"), (B, "9102"), (C, "9103")):
    c.execute("UPDATE empleados SET activo=0, user_id=?, fecha_egreso=date('now','localtime','-3 days') WHERE id=?",
              (num, eid))
    c.execute("INSERT INTO huellas (empleado_id, dedo, plantilla, tamano) VALUES (?, 0, 'x', 1)", (eid,))
    c.execute("DELETE FROM fichajes WHERE empleado_id=? AND timestamp >= date('now','localtime','-3 days')", (eid,))
c.commit()
equipos = cb._lista_equipos(c)
equipos = [e for e in equipos if e["nombre"].endswith("prueba")]


def lecturas(cargados, mudo=False):
    return {e["id"]: ({"ok": False, "error": "timed out", "usuarios": []} if mudo and e["es_acceso"] else
                      {"ok": True, "completa": True, "declarados": len(cargados),
                       "usuarios": [{"user_id": u} for u in cargados]})
            for e in equipos}


def numero(eid):
    return c.execute("SELECT user_id FROM empleados WHERE id=?", (eid,)).fetchone()[0]


noche1 = datetime.now()
# B sigue cargado en los equipos; A y C ya están afuera.
r = cb.cierre_automatico(c, lecturas(["9102"]), equipos, ahora=noche1)
c.commit()
chequear("la primera noche no cierra a nadie", r["cerradas"] == [] and numero(A) == "9101", r)
chequear("anota a los que están afuera", len(r["en_espera"]) == 2, r)
chequear("al que sigue cargado no lo anota",
         c.execute("SELECT 1 FROM bajas_auto_cierre WHERE empleado_id=?", (B,)).fetchone() is None)

h = revision.correr(c, lecturas(["9102"]), equipos, auto=r)
claves = {x["clave"]: x for x in h}
chequear("el informe avisa cuáles se cierran solas", claves.get("bajas_en_espera", {}).get("cuantos") == 2, h)
chequear("y en rojo cuenta solo la que necesita a alguien",
         claves.get("bajas_sin_cerrar", {}).get("cuantos") == 1, claves.get("bajas_sin_cerrar"))

# C se reactiva antes de que se cumpla: era un error.
c.execute("UPDATE empleados SET activo=1, fecha_egreso=NULL WHERE id=?", (C,))
c.commit()

noche2 = noche1 + timedelta(days=1)
r = cb.cierre_automatico(c, lecturas(["9102"]), equipos, ahora=noche2)
c.commit()
chequear("a las 24 horas todavía no cierra", r["cerradas"] == [] and numero(A) == "9101", r)
chequear("el reactivado deja de contar",
         c.execute("SELECT 1 FROM bajas_auto_cierre WHERE empleado_id=?", (C,)).fetchone() is None)
chequear("y conserva número y huellas",
         numero(C) == "9103" and c.execute("SELECT COUNT(*) FROM huellas WHERE empleado_id=?", (C,)).fetchone()[0] == 1)

noche3 = noche1 + timedelta(hours=47, minutes=30)
r = cb.cierre_automatico(c, lecturas(["9102"], mudo=True), equipos, ahora=noche3)
c.commit()
chequear("con un equipo sin leer no cierra aunque se haya cumplido", r["cerradas"] == [] and numero(A) == "9101", r)
chequear("y dice por qué", "Puerta prueba" in (r["suspendido"] or ""), r)
h = revision.correr(c, lecturas(["9102"], mudo=True), equipos, auto=r)
chequear("el informe lo explica en las bajas sin cerrar",
         any(x["clave"] == "bajas_sin_cerrar" and "sin leer" in x["detalle"] for x in h), h)

r = cb.cierre_automatico(c, lecturas(["9102"]), equipos, ahora=noche3)
c.commit()
chequear("a las 47 horas y media, con todo leído, la cierra", r["cerradas"] and numero(A) is None, r)
fila = c.execute("SELECT user_id_anterior FROM empleados WHERE id=?", (A,)).fetchone()
chequear("guarda cuál era su número", fila[0] == "9101")
chequear("olvida sus huellas", c.execute("SELECT COUNT(*) FROM huellas WHERE empleado_id=?", (A,)).fetchone()[0] == 0)
op = c.execute("SELECT motivo, resultado FROM accesos_operaciones WHERE empleado_id=? AND accion='cerrar baja' "
               "ORDER BY id DESC LIMIT 1", (A,)).fetchone()
chequear("y deja constancia de que fue automático", op and op["resultado"] == "cerrada" and "Automático" in op["motivo"],
         dict(op) if op else None)
chequear("al que sigue cargado no lo tocó", numero(B) == "9102")
h = revision.correr(c, lecturas(["9102"]), equipos, auto=r)
chequear("el informe cuenta las cerradas solas, sin color de alarma",
         any(x["clave"] == "bajas_cerradas_solas" and x["nivel"] == "info" for x in h), h)

# B sale del equipo: empieza a contar desde esa noche, no desde su egreso.
noche4 = noche3 + timedelta(days=1)
r = cb.cierre_automatico(c, lecturas([]), equipos, ahora=noche4)
c.commit()
chequear("el que recién sale empieza a contar ahora, aunque su egreso sea viejo",
         r["cerradas"] == [] and numero(B) == "9102", r)
# Y si vuelve a aparecer cargado, la cuenta se reinicia.
r = cb.cierre_automatico(c, lecturas(["9102"]), equipos, ahora=noche4 + timedelta(days=1))
c.commit()
chequear("si vuelve a aparecer en un equipo, deja de contar",
         c.execute("SELECT 1 FROM bajas_auto_cierre WHERE empleado_id=?", (B,)).fetchone() is None)
# Una fichada después del egreso también frena.
c.execute("INSERT INTO fichajes (empleado_id, user_id, timestamp, tipo) VALUES (?, '9102', datetime('now','localtime'), 'entrada')", (B,))
c.commit()
r = cb.cierre_automatico(c, lecturas([]), equipos, ahora=noche4 + timedelta(days=2))
c.commit()
chequear("el que fichó después del egreso no se anota",
         c.execute("SELECT 1 FROM bajas_auto_cierre WHERE empleado_id=?", (B,)).fetchone() is None, r)

c.close()
print(f"\n{'=' * 52}\n  {ok} pasaron, {fallos} fallaron\n{'=' * 52}")
raise SystemExit(1 if fallos else 0)
