"""Cerrar la baja de una persona: sacarla de todos lados y soltar su número.

El circuito que hasta ahora hacía Enterprise a mano. Cuando alguien se va hay
que sacarlo de todas las puertas y del equipo de fichaje, olvidar sus huellas y
liberar su número para que vuelva a estar disponible. Eran cuatro pasos en
cuatro lugares, y cuatro pasos manuales garantizan que «a medio terminar» sea
el estado normal.

**La regla que ordena todo: el número se libera último, y solo si lo anterior
salió completo.** Liberarlo es lo único irreversible del circuito — a partir de
ahí el lector lo va a ofrecer en el próximo alta, porque sugiere siempre el
libre más bajo. Si se libera mientras la persona sigue cargada en una puerta
que no contestó, esa puerta queda con una huella vieja abriendo bajo el nombre
de alguien nuevo. Por eso, ante cualquier cosa que no se pudo completar, el
número **queda ocupado** y la baja sigue en la lista de pendientes hasta que
alguien la retome. Que el trabajo quede a la vista es preferible a soltar un
número sin estar seguro.

**Un equipo que no contesta no es «ya no está ahí».** Es «no sé», y con «no sé»
no se libera nada. Es el mismo criterio de todo el módulo.

**Por qué se sincroniza antes de tocar el equipo de fichaje.** Las últimas
fichadas de esa persona viven en la memoria del lector hasta que alguien las
baja. Si la sacamos del equipo sin bajarlas, se pierden los días que entran en
la liquidación final. Y peor: si llegan después, con el número ya reasignado,
el importador busca quién tiene ese número HOY y se las acredita al nuevo, que
está activo y no dispara ninguna inconsistencia. Sincronizar primero cierra esa
ventana, igual que hace la limpieza automática de los días 1 y 15.

**Lo que no se borra nunca es la fila de la persona.** Se borra lo que es suyo
—la huella, que es un dato biométrico de alguien que ya no tiene nada que ver
con el local— y se conserva lo que es del sistema: que existió, qué número tuvo
y cuándo lo soltó. Sin eso, un número huérfano en una puerta no se puede
explicar, que es justo el problema que este módulo vino a resolver.
"""
import logging

logger = logging.getLogger(__name__)


def _lista_equipos(conn):
    """Los lectores que hay que revisar: las puertas y el de fichaje.

    Todos los que el sistema administra por pull y tienen IP. Un equipo que el
    sistema no administra no puede afirmar nada sobre él, y por eso tampoco
    puede decir que alguien ya no está en ningún lado.

    Trae `ubicacion` aunque acá no se use: estas filas se le pasan tal cual a
    `armar_plan`, que la necesita para nombrar cada puerta. Son las columnas
    que un equipo tiene que tener para poder entrar en el plan, no las que esta
    función mira.
    """
    return [dict(r) for r in conn.execute(
        """SELECT id, nombre, ubicacion, ip, puerto, password, timeout, protocolo,
                  es_acceso, cuenta_asistencia
             FROM dispositivos
            WHERE activo = 1 AND protocolo = 'pull' AND ip IS NOT NULL
              AND (es_acceso = 1 OR cuenta_asistencia = 1)
         ORDER BY es_acceso DESC, orden, id""")]


def ficho_despues_del_egreso(conn, eid):
    """Si siguió fichando después del día en que, según el legajo, se fue.

    Una baja con fichadas posteriores no es una baja: es un legajo
    desactualizado. Puede ser alguien a quien recontrataron y nadie reactivó, o
    alguien que nunca se fue.

    Cerrar esa baja es el peor error posible del módulo: le saca el número, lo
    borra de todos los equipos y lo deja sin poder fichar **estando en su
    puesto**. Pasó: tres personas en un día, y una de ellas venía trabajando
    desde hacía cinco meses con el legajo diciendo que se había ido.

    Se cuentan solo los días ESTRICTAMENTE posteriores al egreso. Una pasada el
    mismo día del egreso es ambigua --un turno que cierra tarde, un reloj
    corrido-- y frenar por eso sería frenar siempre.

    Y se descartan las fichadas con fecha imposible: hay equipos con el reloj en
    2103, y esas no dicen nada sobre si alguien vino a trabajar.
    """
    fila = conn.execute("""
        SELECT COUNT(*) AS n, MAX(f.timestamp) AS ultima
          FROM fichajes f
          JOIN empleados e ON e.id = f.empleado_id
         WHERE f.empleado_id = ?
           AND e.fecha_egreso IS NOT NULL
           AND date(f.timestamp) > e.fecha_egreso
           AND f.timestamp < '2030-01-01'
    """, (eid,)).fetchone()
    if not fila or not fila["n"]:
        return None
    return {"cuantas": fila["n"], "ultima": fila["ultima"]}


def ya_lo_sacamos(conn, eid, numero, equipo_id):
    """Si el sistema ya sacó a esta persona de ese equipo y no la volvió a cargar.

    Entonces el número que ese equipo tiene hoy es de otra persona: el lector
    lo vio libre y se lo dio al próximo alta, porque sugiere siempre el libre
    más bajo. Pasó (Happening, el 24): la baja quedó sin cerrar, el número se
    reasignó, y «Cerrar la baja» habría borrado del lector a la persona nueva.

    Devuelve la fecha en que se lo sacó, o None.
    """
    fila = conn.execute(
        """SELECT accion, creado_en FROM accesos_operaciones
            WHERE dispositivo_id = ? AND empleado_id = ? AND user_id = ?
              AND ((accion = 'sacar' AND resultado = 'sacado')
                OR (accion = 'cargar' AND resultado = 'cargado'))
         ORDER BY id DESC LIMIT 1""", (equipo_id, eid, numero)).fetchone()
    return fila["creado_en"] if fila and fila["accion"] == "sacar" else None


def _nombre_ajeno(empleado, en_equipo):
    """El nombre del equipo, si no se parece en nada al de esta persona.

    Es una sospecha, no una certeza: un lector puede tener «FEDE» para
    Federico. Por eso frena pero se puede pasar por encima (`forzar`), a
    diferencia de `ya_lo_sacamos`, que es un hecho.
    """
    from sync.lectores import _mismo_nombre

    propios = [n for n in ((empleado.get("nombre_lector") or "").strip(),
                           f"{empleado.get('apellido') or ''} {empleado.get('nombre') or ''}".strip())
               if n]
    if not propios or any(_mismo_nombre(en_equipo or "", n) for n in propios):
        return None
    return en_equipo


def _trabaja(conn, eid):
    from sync.plan_accesos import trabaja_hoy
    fila = conn.execute(
        f"SELECT {trabaja_hoy('e')} AS trabaja FROM empleados e WHERE e.id = ?",
        (eid,)).fetchone()
    return None if fila is None else bool(fila["trabaja"])


def cerrar(conn, empleado: dict, sincronizar=None, sacar=None, leer=None,
           forzar=False) -> dict:
    """
    Deja a esa persona fuera de todos los equipos y, si lo logra, suelta su número.

    Antes de borrar el número de un equipo se fija que sea ella. Si el sistema
    ya la había sacado de ahí, el que está es otro y no se lo toca. Si el
    nombre del equipo no se parece al suyo, no se lo toca salvo `forzar`, que
    es la respuesta de alguien que miró y dice que sí es ella.

    `sincronizar`, `sacar` y `leer` se pueden pasar para las pruebas; en
    producción son las funciones de verdad. No se importan arriba a propósito:
    traer el lector y el downloader al importar este módulo ataría la base a la
    red para cualquiera que lo use.

    Devuelve siempre el detalle equipo por equipo, haya terminado o no. Un
    cierre a medias no es una falla: es trabajo que quedó, y la próxima pasada
    lo retoma desde donde está.
    """
    if sincronizar is None:
        from sync.downloader import sync_attendances as sincronizar
    if sacar is None:
        from sync.escritura import sacar_de_puerta as sacar
    if leer is None:
        from sync.lectores import leer_cargados as leer

    numero = str(empleado.get("user_id") or "").strip()
    eid = empleado["id"]

    # El portón: mientras la persona todavía trabaje no se toca nada. Una baja
    # adelantada se carga hoy con fecha futura y sigue fichando y entrando hasta
    # la víspera; cerrarla el día que se cargó la deja afuera antes de tiempo.
    if _trabaja(conn, eid):
        return {"ok": False, "no_corresponde": True, "equipos": [],
                "error": "Todavía trabaja: la baja tiene fecha futura. "
                         "Se puede cerrar recién a partir del día de egreso."}
    if not numero:
        return {"ok": False, "sin_numero": True, "equipos": [],
                "error": "No tiene número asignado: no hay nada que liberar."}

    # El otro portón, y el que más importa: dice que se fue pero sigue viniendo.
    sigue = ficho_despues_del_egreso(conn, eid)
    if sigue:
        return {"ok": False, "sigue_fichando": True, "equipos": [],
                "error": f"Fichó {sigue['cuantas']} vez/veces DESPUÉS de su fecha "
                         f"de egreso, la última el {sigue['ultima']}. Esa baja no "
                         f"es real: revisá el legajo antes de cerrarla. Cerrarla "
                         f"lo dejaría sin poder fichar estando en su puesto."}

    equipos = _lista_equipos(conn)
    if not equipos:
        return {"ok": False, "equipos": [],
                "error": "No hay ningún lector que el sistema administre."}

    # El de fichaje primero, pero sincronizando antes de tocarlo: sus últimas
    # fichadas están en la memoria del equipo y se van con él.
    sync = None
    if any(e["cuenta_asistencia"] for e in equipos):
        try:
            sync = sincronizar()
        except Exception as exc:
            sync = {"error": f"{type(exc).__name__}: {exc}"}

    # Las puertas primero y el de fichaje al final: `_lista_equipos` ya viene
    # ordenado así.
    resultados, pendientes = [], []
    for eq in equipos:
        es_maestro = bool(eq["cuenta_asistencia"]) and not eq["es_acceso"]

        # Si alguna puerta quedó pendiente, el equipo de fichaje NO se toca.
        #
        # Las dos mitades no cuestan lo mismo. Que alguien siga cargado en una
        # puerta de más es un pendiente: se ve en el plan y se retoma. Que lo
        # saquemos del equipo de fichaje lo deja sin poder marcar, y si la baja
        # resulta estar mal --pasó-- eso es justo lo único que necesitaba.
        #
        # Así que ante una limpieza incompleta se conserva lo que protege a la
        # persona y se deja pendiente lo que protege a la puerta. Las puertas
        # que sí se limpiaron quedan limpias: eso no se deshace.
        if es_maestro and pendientes:
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "no se tocó", "ok": False,
                               "detalle": "quedó pendiente " + ", ".join(pendientes)
                                          + ": no se lo saca del fichaje hasta "
                                            "poder completar las puertas"})
            pendientes.append(eq["nombre"])
            continue

        # Sin un sync limpio no se saca a nadie del equipo de fichaje: sería
        # perder sus últimos días de trabajo.
        if es_maestro and (sync is None or sync.get("error")):
            motivo = (sync or {}).get("error") or "no se pudo sincronizar"
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "no se tocó", "ok": False,
                               "detalle": f"no se bajaron sus fichadas: {motivo}"})
            pendientes.append(eq["nombre"])
            continue

        lectura = leer(eq)
        if not lectura.get("ok"):
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "no contestó", "ok": False,
                               "detalle": lectura.get("error")})
            pendientes.append(eq["nombre"])
            continue

        # Una lista corta no autoriza a concluir que no está: puede estar en la
        # parte que no se leyó.
        if lectura.get("completa") is False:
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "lectura incompleta", "ok": False,
                               "detalle": f"dice tener {lectura.get('declarados')} "
                                          f"y se leyeron {len(lectura['usuarios'])}"})
            pendientes.append(eq["nombre"])
            continue

        cargado = next((u for u in lectura["usuarios"] if u["user_id"] == numero), None)
        if cargado is None:
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "ya no estaba", "ok": True, "detalle": None})
            continue

        # Que el número esté no quiere decir que sea ella.
        sacado_el = ya_lo_sacamos(conn, eid, numero, eq["id"])
        if sacado_el:
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "ya no estaba", "ok": True,
                               "detalle": f"se la sacó el {sacado_el[:10]}; el {numero} "
                                          f"que tiene ahora es otra persona"
                                          + (f" ({cargado['nombre']})" if cargado.get("nombre") else "")})
            continue
        ajeno = None if forzar else _nombre_ajeno(empleado, cargado.get("nombre"))
        if ajeno:
            resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                               "accion": "no se tocó", "ok": False, "otra_persona": ajeno,
                               "detalle": f"el {numero} está a nombre de «{ajeno}», "
                                          f"que no parece ser esta persona"})
            pendientes.append(eq["nombre"])
            continue

        r = sacar(eq, numero)
        salio = bool(r.get("ok")) or bool(r.get("no_estaba"))
        resultados.append({"equipo": eq["nombre"], "id": eq["id"],
                           "accion": "sacado" if salio else "no se pudo sacar",
                           "ok": salio, "detalle": r.get("error"),
                           "respaldo": r.get("respaldo")})
        if not salio:
            pendientes.append(eq["nombre"])

    if pendientes:
        return {"ok": False, "equipos": resultados, "pendientes": pendientes,
                "liberado": False, "huellas_olvidadas": 0,
                "otra_persona": [{"equipo": r["equipo"], "nombre": r["otra_persona"]}
                                 for r in resultados if r.get("otra_persona")],
                "error": "Quedó sin terminar en: " + ", ".join(pendientes)
                         + ". El número sigue ocupado hasta completarlo."}

    # Salió de todos lados. Recién acá se borra lo que es suyo y se suelta el
    # número, en una sola transacción: que quede la huella borrada y el número
    # tomado es recuperable, al revés no.
    from sync.huellas import olvidar

    olvidadas = olvidar(conn, eid)
    conn.execute("""UPDATE empleados
                       SET user_id_anterior = user_id,
                           user_id_liberado_en = datetime('now','localtime'),
                           user_id = NULL
                     WHERE id = ?""", (eid,))
    logger.info("Baja cerrada: empleado %s, número %s liberado, %s huella(s) olvidadas",
                eid, numero, olvidadas)
    return {"ok": True, "equipos": resultados, "pendientes": [],
            "liberado": True, "numero": numero, "huellas_olvidadas": olvidadas,
            "error": None}


def _donde_esta(conn, eid, numero, lecturas, equipos):
    """En qué equipos sigue cargada esa persona, según una lectura ya hecha.

    No cuenta los equipos de donde el sistema ya la sacó: si el número está
    ahí, es de otra persona (ver `ya_lo_sacamos`).
    """
    estaba = []
    for eq in equipos:
        lec = lecturas.get(eq["id"]) or {}
        if not lec.get("ok"):
            continue
        if (any(u["user_id"] == numero for u in lec["usuarios"])
                and not ya_lo_sacamos(conn, eid, numero, eq["id"])):
            estaba.append(eq["nombre"])
    return estaba


def _lecturas_confiables(lecturas, equipos):
    """Los equipos que no se pudieron leer enteros, con el motivo.

    Una lista corta cuenta como no leída. Que alguien no aparezca en los 149
    usuarios que se leyeron de los 150 que el equipo dice tener no significa
    que no esté: puede estar en el que falta.
    """
    problemas = []
    for eq in equipos:
        lec = lecturas.get(eq["id"]) or {}
        if not lec.get("ok"):
            problemas.append((eq["nombre"], lec.get("error") or "no contestó"))
        elif lec.get("completa") is False:
            problemas.append((eq["nombre"],
                              f"dice tener {lec.get('declarados')} y se leyeron "
                              f"{len(lec['usuarios'])}"))
    return problemas


def comprobar(conn, lecturas, equipos) -> dict:
    """Para cada baja pendiente, en qué equipos sigue cargada.

    Es lo que la lista sola no puede decir: ella mira la base, y la base no
    sabe qué tiene cargado un lector. Se hace a pedido y no al abrir la lista
    porque son ocho equipos y varios segundos; pagarlo siempre, para una
    pantalla que se abre a mirar, sería cobrarle a todos lo que necesita uno.

    No cierra nada. Sirve para saber antes de apretar cuáles van a salir
    limpias y cuáles tienen trabajo.
    """
    from sync.bajas import pendientes as _pendientes

    personas = []
    for p in _pendientes(conn):
        numero = (p["user_id"] or "").strip()
        donde = _donde_esta(conn, p["id"], numero, lecturas, equipos) if numero else []
        personas.append({**p, "en_equipos": donde, "afuera": not donde})
    problemas = _lecturas_confiables(lecturas, equipos)
    return {"personas": personas,
            "equipos_con_problema": [{"equipo": n, "motivo": m} for n, m in problemas],
            "confiable": not problemas}


def cerrar_afuera(conn, lecturas, equipos) -> dict:
    """Cierra de una vez todas las bajas que ya no están en ningún equipo.

    No le escribe nada a ningún lector: esta gente ya salió, lo único que
    queda es la parte de base —olvidar las huellas y soltar el número—. Es el
    caso de la puesta en marcha, donde se juntaron años de bajas que nadie
    podía cerrar porque no había con qué.

    **Si algún equipo no contestó, no cierra a nadie.** No es exceso de celo:
    «no aparece» en una lectura que falló no significa «no está», y soltar un
    número mientras la persona sigue cargada en esa puerta lo pone en
    circulación con la huella vieja todavía abriendo. Con un equipo mudo no se
    puede afirmar de NADIE que esté afuera, así que la tanda entera espera.

    A los que siguen cargados no los toca. Para ésos el camino es el plan de
    cambios, que los saca de cada puerta en una sola conexión, y después esta
    misma tanda los cierra.
    """
    from sync.huellas import olvidar

    problemas = _lecturas_confiables(lecturas, equipos)
    if problemas:
        return {"ok": False, "cerradas": 0, "siguen": 0, "detalle": [],
                "equipos_con_problema": [{"equipo": n, "motivo": m}
                                         for n, m in problemas],
                "error": "No se pudo leer entero: "
                         + ", ".join(n for n, _ in problemas)
                         + ". Con un equipo sin leer no se puede afirmar que "
                           "nadie esté afuera, así que no se cerró ninguna."}

    from sync.bajas import pendientes as _pendientes

    cerradas, siguen, detalle = 0, 0, []
    fichando = 0
    for p in _pendientes(conn):
        numero = (p["user_id"] or "").strip()
        quien = f"{p['apellido']}, {p['nombre']}".strip(", ")

        # El mismo portón que en el cierre de a uno: una baja con fichadas
        # posteriores no es una baja. En una tanda importa más, porque nadie
        # mira caso por caso.
        marcando = ficho_despues_del_egreso(conn, p["id"])
        if marcando:
            fichando += 1
            detalle.append({"empleado_id": p["id"], "empleado": quien,
                            "cerrada": False, "sigue_fichando": True,
                            "ultima_fichada": marcando["ultima"]})
            continue

        donde = _donde_esta(conn, p["id"], numero, lecturas, equipos) if numero else []
        if donde:
            siguen += 1
            detalle.append({"empleado_id": p["id"], "empleado": quien,
                            "cerrada": False, "en_equipos": donde})
            continue

        olvidadas = olvidar(conn, p["id"])
        if numero:
            conn.execute("""UPDATE empleados
                               SET user_id_anterior = user_id,
                                   user_id_liberado_en = datetime('now','localtime'),
                                   user_id = NULL
                             WHERE id = ?""", (p["id"],))
        cerradas += 1
        detalle.append({"empleado_id": p["id"], "empleado": quien, "cerrada": True,
                        "numero": numero or None, "huellas_olvidadas": olvidadas})

    logger.info("Cierre en tanda: %s cerradas, %s siguen cargadas, "
                "%s fichando despues del egreso", cerradas, siguen, fichando)
    return {"ok": True, "cerradas": cerradas, "siguen": siguen,
            "fichando": fichando, "detalle": detalle,
            "equipos_con_problema": [], "error": None}


# ── Cierre automático ─────────────────────────────────────────────────────────

ESPERA_AUTO_HORAS = 46   # «48 horas»: dos noches de revisión, con margen porque
                         # la corrida no sale siempre al mismo minuto


def cierre_automatico(conn, lecturas, equipos, ahora=None) -> dict:
    """Cierra solas las bajas que ya están afuera de todo, con 48 horas de espera.

    Lo corre la revisión de la madrugada, que ya leyó todos los equipos. Hace lo
    mismo que «Cerrar las que ya están afuera» —olvidar huellas y soltar el
    número, sin escribirle nada a ningún lector— pero sin que nadie tenga que
    acordarse: a mano, las bajas se juntaban de a decenas.

    **Por qué espera.** Las dos cosas que hace no tienen vuelta atrás: la huella
    se borra y el número lo toma el próximo que se enrole. La espera es el
    margen para corregir una baja cargada por error: si la reactivan antes, no
    se perdió nada. Se cuenta desde la primera noche que la encontró en
    condiciones de cerrarse (`bajas_auto_cierre`), no desde el egreso: muchas
    bajas se cargan días después, y contando desde el egreso se cerrarían la
    misma noche.

    **Las mismas protecciones que el cierre a mano:** con un equipo sin leer
    entero no cierra a nadie (y no empieza a contar a nadie nuevo); al que fichó
    después del egreso o sigue cargado en algún equipo no lo toca, y si estaba
    contando, vuelve a empezar.

    Devuelve {cerradas, en_espera, suspendido}: nombres para el informe.
    """
    from datetime import datetime, timedelta
    from sync.bajas import pendientes as _pendientes
    from sync.huellas import olvidar

    ahora = ahora or datetime.now()
    marca_ahora = ahora.strftime("%Y-%m-%d %H:%M:%S")
    limite = (ahora - timedelta(hours=ESPERA_AUTO_HORAS)).strftime("%Y-%m-%d %H:%M:%S")

    pend = list(_pendientes(conn))
    ids = {p["id"] for p in pend}
    # El que ya no está pendiente (lo reactivaron o lo cerraron a mano) deja de contar.
    for (eid,) in conn.execute("SELECT empleado_id FROM bajas_auto_cierre").fetchall():
        if eid not in ids:
            conn.execute("DELETE FROM bajas_auto_cierre WHERE empleado_id=?", (eid,))

    problemas = _lecturas_confiables(lecturas, equipos)
    vistas = {r[0]: r[1] for r in conn.execute(
        "SELECT empleado_id, vista_en FROM bajas_auto_cierre")}

    if problemas:
        en_espera = [{"empleado": f"{p['apellido']}, {p['nombre']}".strip(", "),
                      "desde": vistas[p["id"]]} for p in pend if p["id"] in vistas]
        return {"cerradas": [], "en_espera": en_espera,
                "suspendido": ", ".join(n for n, _ in problemas)}

    cerradas, en_espera = [], []
    for p in pend:
        quien = f"{p['apellido']}, {p['nombre']}".strip(", ")
        numero = (p["user_id"] or "").strip()
        listo = (not ficho_despues_del_egreso(conn, p["id"])
                 and not (_donde_esta(conn, p["id"], numero, lecturas, equipos) if numero else []))
        if not listo:
            conn.execute("DELETE FROM bajas_auto_cierre WHERE empleado_id=?", (p["id"],))
            continue
        vista = vistas.get(p["id"])
        if not vista:
            conn.execute("INSERT INTO bajas_auto_cierre (empleado_id, vista_en) VALUES (?, ?)",
                         (p["id"], marca_ahora))
            en_espera.append({"empleado": quien, "desde": marca_ahora})
            continue
        if vista > limite:
            en_espera.append({"empleado": quien, "desde": vista})
            continue

        olvidadas = olvidar(conn, p["id"])
        if numero:
            conn.execute("""UPDATE empleados
                               SET user_id_anterior = user_id,
                                   user_id_liberado_en = datetime('now','localtime'),
                                   user_id = NULL
                             WHERE id = ?""", (p["id"],))
        conn.execute("DELETE FROM bajas_auto_cierre WHERE empleado_id=?", (p["id"],))
        conn.execute(
            """INSERT INTO accesos_operaciones (user_id, empleado_id, accion, motivo, resultado, detalle)
               VALUES (?, ?, 'cerrar baja', ?, 'cerrada', ?)""",
            (numero or None, p["id"],
             f"Automático: fuera de todos los equipos desde {vista[:16]}"
             + (f", número {numero} liberado" if numero else ""),
             f"{olvidadas} huella(s) olvidadas — revisión nocturna"))
        cerradas.append(quien)
        logger.info("Baja cerrada sola: empleado %s, número %s, %s huella(s)", p["id"], numero, olvidadas)

    return {"cerradas": cerradas, "en_espera": en_espera, "suspendido": None}
