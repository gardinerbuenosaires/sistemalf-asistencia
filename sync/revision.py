"""La revisión nocturna: mira todo una vez por día y deja un informe.

**Para qué existe.** El sistema tiene media docena de pantallas que solo hablan
si alguien las abre: el plan de cambios, las bajas pendientes, el respaldo de
huellas, los relojes. Cada una contesta bien lo suyo, y ninguna avisa. Con una
baja por mes es perfectamente posible que pasen seis meses sin que nadie entre
a mirar, y lo que se acumula ahí no es desprolijidad: es gente que sigue
abriendo puertas después de irse.

**No le escribe a ningún equipo.** Un proceso que corrige solo a las tres de
la mañana es el que deja a alguien afuera un domingo a las siete sin que nadie
sepa por qué. Lee, cuenta y deja dicho lo que encontró; lo que toca un lector
sigue siendo de una persona, a la luz del día.

**La única excepción es de base: cerrar bajas que ya están afuera de todo**
(2026-12). No saca a nadie de ninguna puerta: olvida huellas y suelta números de
gente que ya no está cargada en ningún lado. A mano se juntaban de a decenas.
Espera 48 horas desde que la encuentra lista, para que una baja cargada por
error se pueda corregir; ver sync.cierre_baja.cierre_automatico.

**Cuenta, no lista.** Cada hallazgo es un número y un lugar donde mirarlo, no
la enumeración de cada caso. Una puerta con ochenta personas cargadas de más
tiene que ocupar un renglón —«Vinos: 80 personas que no corresponden»— y no
ochenta: un informe que no entra en la pantalla no se lee, y el detalle ya está
en la pantalla que corresponde, que además es donde se arregla.

**Dos niveles.** Rojo es lo que significa que alguien puede entrar donde no
debe, o que el sistema perdió contacto con un lector. Ámbar es trabajo que
puede esperar a la semana. Si todo fuera rojo, nada sería rojo.

**Cada hallazgo dice con qué permiso se ve.** El informe mezcla accesos con
asistencia, y quien no puede mirar quién abre qué puerta tampoco puede verlo
contado. Si no, la línea del tablero diría «3 cosas» y al abrirla mostraría una.
"""
import logging

logger = logging.getLogger(__name__)

ROJO, AMBAR, INFO = "rojo", "ambar", "info"


def _hallazgo(nivel, clave, titulo, cuantos, donde, permiso, detalle=None):
    return {"nivel": nivel, "clave": clave, "titulo": titulo, "cuantos": cuantos,
            "donde": donde, "permiso": permiso, "detalle": detalle}


def _equipos_mudos(lecturas, equipos):
    """Los que no contestaron o contestaron a medias.

    Una lista corta cuenta como no leída, y va en rojo junto con el silencio
    total: las dos significan lo mismo para quien tiene que decidir algo —no se
    sabe qué hay en ese equipo— y de las dos la lista corta es la peor, porque
    parece una respuesta.
    """
    mudos = []
    for eq in equipos:
        lec = lecturas.get(eq["id"]) or {}
        if not lec.get("ok"):
            mudos.append(f"{eq['nombre']} ({lec.get('error') or 'no contestó'})")
        elif lec.get("completa") is False:
            mudos.append(f"{eq['nombre']} (dice tener {lec.get('declarados')} "
                         f"y se leyeron {len(lec['usuarios'])})")
    return mudos


def correr(conn, lecturas, equipos, plan=None, respaldo=None, auto=None) -> list:
    """Arma la lista de hallazgos. No escribe nada en ningún equipo.

    `auto`: lo que hizo el cierre automático de bajas esa misma corrida."""
    from sync.bajas import resumen as resumen_bajas
    from sync.huellas import resumen as resumen_huellas

    hallazgos = []

    # ── Rojo ──────────────────────────────────────────────────────────────
    mudos = _equipos_mudos(lecturas, equipos)
    if mudos:
        hallazgos.append(_hallazgo(
            ROJO, "equipos_mudos", "equipo(s) sin leer", len(mudos),
            "Configuracion > Dispositivos", "accesos:ver", "; ".join(mudos)))

    # Numeros que aparecen dos veces dentro de un mismo lector. Nadie los veia:
    # el sistema arma su lista indexada por numero y uno pisa al otro. Va en
    # rojo porque rompe todo lo que viene despues -- sobre todo los borrados,
    # que van por ranura y pueden llevarse el que no era.
    con_repetidos = []
    for d in equipos:
        lec = lecturas.get(d["id"]) or {}
        if lec.get("ok") and lec.get("repetidos"):
            con_repetidos.append(
                f"{d['nombre']}: " + ", ".join(sorted(lec["repetidos"])))
    if con_repetidos:
        hallazgos.append(_hallazgo(
            ROJO, "numeros_repetidos", "lector(es) con un numero cargado dos veces",
            len(con_repetidos), "Configuracion > Dispositivos", "accesos:ver",
            "; ".join(con_repetidos)))

    # Las que se van a cerrar solas no son trabajo de nadie: no cuentan en rojo.
    bajas = resumen_bajas(conn)
    en_espera = (auto or {}).get("en_espera") or []
    sin_cerrar = bajas["pendientes"] - len(en_espera)
    if sin_cerrar > 0:
        hallazgos.append(_hallazgo(
            ROJO, "bajas_sin_cerrar", "baja(s) sin cerrar", sin_cerrar,
            "Configuracion > Dispositivos > Bajas pendientes", "accesos:ver",
            "Siguen cargadas en algún equipo o fichando después del egreso"
            if not (auto or {}).get("suspendido") else
            "Con " + auto["suspendido"] + " sin leer no se puede cerrar ninguna"))

    # Fichadas de gente dada de baja. Se registran desde siempre y hasta hoy no
    # las miraba nadie: hay endpoint y no hay pantalla.
    try:
        fichadas = conn.execute(
            "SELECT COUNT(*) FROM inconsistencias "
            " WHERE tipo = 'fichaje_baja' AND resuelta = 0").fetchone()[0]
    except Exception:
        fichadas = 0
    if fichadas:
        hallazgos.append(_hallazgo(
            ROJO, "fichaje_baja", "fichada(s) de alguien dado de baja", fichadas,
            "Registro", "asistencia:ver",
            "O la baja no llegó al lector, o su número ya es de otra persona"))

    # Cargados donde no les corresponde, por puerta y contados. El detalle --
    # quién es cada uno -- está en el plan, que además es donde se saca.
    if plan:
        for puerta in plan.get("puertas", []):
            de_mas = [s for s in puerta.get("sacar", [])
                      if s.get("motivo") in ("egresado", "desconocido", "sin_derecho")]
            if de_mas:
                hallazgos.append(_hallazgo(
                    ROJO, f"sobran:{puerta['id']}",
                    f"en {puerta['nombre']}: persona(s) que no corresponden",
                    len(de_mas), "Configuracion > Dispositivos > Plan de cambios",
                    "accesos:ver",
                    "Abren esa puerta y no deberían"))

    # ── Ámbar ─────────────────────────────────────────────────────────────
    if plan:
        sin_perfil = sum(
            1 for p in plan.get("puertas", [])
            for s in p.get("sacar", []) if s.get("motivo") == "sin_perfil")
        if sin_perfil:
            hallazgos.append(_hallazgo(
                AMBAR, "sin_perfil", "cargado(s) sin perfil asignado", sin_perfil,
                "Configuracion > Dispositivos > Plan de cambios", "accesos:ver",
                "Hasta que se les asigne uno, el sistema no sabe qué les toca"))

        faltan = sum(len(p.get("agregar", [])) for p in plan.get("puertas", []))
        if faltan:
            hallazgos.append(_hallazgo(
                AMBAR, "faltan_cargar", "persona(s) a las que les falta una puerta",
                faltan, "Configuracion > Dispositivos > Plan de cambios",
                "accesos:ver", "Su perfil se la da y el lector no las tiene"))

    # Que el equipo tenga menos huellas de las respaldadas es una senial: a esa
    # persona le pasó algo en el lector. Se conserva el respaldo y se avisa.
    if respaldo and respaldo.get("conservadas"):
        hallazgos.append(_hallazgo(
            AMBAR, "huellas_de_menos_en_equipo",
            "persona(s) con menos huellas en el equipo que en el respaldo",
            respaldo["conservadas"], "Configuracion > Dispositivos > Huellas",
            "accesos:ver",
            "El respaldo se conservó. Puede que se les haya reescrito el registro"))
    if respaldo and respaldo.get("error"):
        hallazgos.append(_hallazgo(
            AMBAR, "respaldo_fallo", "no se pudieron respaldar las huellas", 1,
            "Configuracion > Dispositivos > Huellas", "accesos:ver",
            respaldo["error"]))

    if en_espera:
        hallazgos.append(_hallazgo(
            AMBAR, "bajas_en_espera", "baja(s) que se cierran solas en 1 o 2 días",
            len(en_espera), "Configuracion > Dispositivos > Bajas pendientes", "accesos:ver",
            "Si alguna fue un error, reactivala antes: "
            + "; ".join(f"{b['empleado']} (desde {b['desde'][8:10]}/{b['desde'][5:7]})"
                        for b in en_espera)))

    if (auto or {}).get("cerradas"):
        hallazgos.append(_hallazgo(
            INFO, "bajas_cerradas_solas", "baja(s) cerradas solas", len(auto["cerradas"]),
            "Configuracion > Dispositivos > Bajas pendientes", "accesos:ver",
            "Huellas olvidadas y número liberado: " + "; ".join(auto["cerradas"])))

    huellas = resumen_huellas(conn)
    if huellas.get("sin_respaldo"):
        hallazgos.append(_hallazgo(
            AMBAR, "sin_respaldo", "persona(s) sin huella respaldada",
            huellas["sin_respaldo"], "Configuracion > Dispositivos > Huellas",
            "accesos:ver",
            "Si el equipo de fichaje se pierde, vuelven a enrolar el dedo"))

    orden = {ROJO: 0, AMBAR: 1, INFO: 2}
    hallazgos.sort(key=lambda h: (orden[h["nivel"]], -h["cuantos"]))
    return hallazgos


def guardar(conn, hallazgos, error=None) -> int:
    """Deja el informe en la base. Devuelve el id de la corrida.

    Se guarda en vez de calcularse cuando alguien abre el tablero porque leer
    ocho lectores son varios segundos: una pantalla que se abre cien veces por
    día no puede pagar eso. Y guardarlo da lo otro que hace falta —cuándo
    corrió— que es lo que distingue «no hay nada» de «no corrió».
    """
    import json

    cur = conn.execute(
        """INSERT INTO revisiones (hallazgos, rojos, ambares, error)
           VALUES (?, ?, ?, ?)""",
        (json.dumps(hallazgos, ensure_ascii=False),
         sum(1 for h in hallazgos if h["nivel"] == ROJO),
         sum(1 for h in hallazgos if h["nivel"] == AMBAR),
         error))
    # Se conservan las últimas; el valor de esto es el estado de hoy y poder
    # mirar unos días atrás, no un archivo histórico.
    conn.execute("""DELETE FROM revisiones WHERE id NOT IN
                      (SELECT id FROM revisiones ORDER BY id DESC LIMIT 30)""")
    return cur.lastrowid


def ultima(conn, permisos=None) -> dict:
    """La última corrida, con los hallazgos que ese usuario puede ver.

    `permisos` es un conjunto de "modulo:accion". Si es None no se filtra —lo
    usan las pruebas y los scripts—; la pantalla siempre pasa los del usuario.
    """
    import json

    fila = conn.execute(
        """SELECT id, corrida_en, hallazgos, rojos, ambares, error
             FROM revisiones ORDER BY id DESC LIMIT 1""").fetchone()
    if not fila:
        return {"corrio": False, "corrida_en": None, "hallazgos": [],
                "rojos": 0, "ambares": 0, "error": None}

    hallazgos = json.loads(fila["hallazgos"] or "[]")
    if permisos is not None:
        hallazgos = [h for h in hallazgos if h["permiso"] in permisos]
    return {"corrio": True, "corrida_en": fila["corrida_en"],
            "hallazgos": hallazgos,
            "rojos": sum(1 for h in hallazgos if h["nivel"] == ROJO),
            "ambares": sum(1 for h in hallazgos if h["nivel"] == AMBAR),
            "error": fila["error"]}


def corrida_completa() -> dict:
    """Lee todo, arma el informe y lo guarda. Es lo que corre de madrugada.

    Vive aca y no en el scheduler para que el boton de «correr ahora» haga
    EXACTAMENTE lo mismo que el trabajo de las 3. Si fueran dos caminos, el
    boton probaria uno y el que corre todas las noches seria el otro -- y lo
    que se quiere verificar apretandolo es justamente el de la madrugada.

    Devuelve {ok, hallazgos, error}. Si algo falla, lo guarda como corrida
    fallada: un informe que no aparece y una revision rota se ven igual desde
    el tablero si no se anota.
    """
    from db.database import db_session
    from sync.cierre_baja import _lista_equipos
    from sync.lectores import leer_cargados_varios
    from sync.plan_accesos import armar_plan

    try:
        with db_session() as conn:
            equipos = _lista_equipos(conn)
        if not equipos:
            with db_session() as conn:
                guardar(conn, [], error="No hay ningun lector que el sistema administre")
            return {"ok": False, "hallazgos": [],
                    "error": "No hay ningun lector que el sistema administre"}

        lecturas = leer_cargados_varios(equipos)
        puertas = [e for e in equipos if e["es_acceso"]]
        maestros = [e for e in equipos if e["cuenta_asistencia"] and not e["es_acceso"]]

        # El respaldo de huellas, antes de mirar nada. Va aca y no en un boton
        # porque un respaldo que depende de que alguien se acuerde esta viejo
        # justo el dia que hace falta. Y va ANTES de los hallazgos para que el
        # informe cuente lo que quedo, no lo que habia.
        respaldo = None
        if maestros:
            from sync.huellas import respaldar_desde
            with db_session() as conn:
                respaldo = respaldar_desde(conn, maestros[0])
            logger.info("Respaldo de huellas: %s", respaldo)

        # El cierre automático va antes del plan y del informe, por lo mismo que
        # el respaldo: que lo que se cuente sea lo que quedó.
        from sync.cierre_baja import cierre_automatico
        with db_session() as conn:
            auto = cierre_automatico(conn, lecturas, equipos)
        logger.info("Cierre automatico de bajas: %s", auto)

        with db_session() as conn:
            plan = armar_plan(conn, puertas, lecturas,
                              lecturas.get(maestros[0]["id"]) if maestros else None)
            hallazgos = correr(conn, lecturas, equipos, plan, respaldo, auto)
            guardar(conn, hallazgos)
        logger.info("Revision: %s hallazgo(s)", len(hallazgos))
        return {"ok": True, "hallazgos": hallazgos, "error": None}
    except Exception as e:
        logger.error("Error en la revision: %s", e)
        try:
            with db_session() as conn:
                guardar(conn, [], error=f"{type(e).__name__}: {e}")
        except Exception:
            pass
        return {"ok": False, "hallazgos": [], "error": f"{type(e).__name__}: {e}"}
