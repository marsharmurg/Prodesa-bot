from datetime import datetime, timedelta
import os
import threading
import time
from flask import Flask
import psycopg2
import telebot
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
)

# --- SERVIDOR WEB DUMMY PARA RENDER ---
app = Flask(__name__)


@app.route("/")
def home():
  return "Bot activo y saludable", 200


def run_web_server():
  port = int(os.environ.get("PORT", 8080))
  app.run(host="0.0.0.0", port=port)


threading.Thread(target=run_web_server, daemon=True).start()

# --- CONFIGURACIÓN DEL BOT Y BASE DE DATOS ---
TOKEN = os.environ.get("BOT_TOKEN")
DATABASE_URL = os.environ.get("DATABASE_URL")

bot = telebot.TeleBot(TOKEN)

# Memoria temporal para operaciones con botones (selección de múltiples créditos)
pending_ops = {}


def get_conn():
  return psycopg2.connect(DATABASE_URL)


def ahora_sv():
  # Ajuste de zona horaria a El Salvador (UTC-6)
  return datetime.now() - timedelta(hours=6)


def parse_fecha(txt):
  txt = txt.strip().replace("/", " ").replace("-", " ")
  try:
    return datetime.strptime(txt, "%d %m %Y")
  except Exception:
    return ahora_sv()


def format_fecha(dt):
  return dt.strftime("%d %m %Y")


def obtener_festivos_locales(year):
  return [
      f"01 01 {year}",  # Año Nuevo
      f"01 05 {year}",  # Día del Trabajo
      f"10 05 {year}",  # Día de la Madre
      f"17 06 {year}",  # Día del Padre
      f"05 08 {year}",  # Fiestas Agostinas
      f"06 08 {year}",  # Fiestas Agostinas
      f"15 09 {year}",  # Independencia
      f"02 11 {year}",  # Día de los Difuntos
      f"25 12 {year}",  # Navidad
  ]


def calcular_vencimiento(fecha_inicio, dias_plazo, festivos_extra=None):
  if festivos_extra is None:
    festivos_extra = []

  actual = fecha_inicio
  dias_contados = 0

  while dias_contados < dias_plazo:
    actual += timedelta(days=1)
    str_actual = format_fecha(actual)
    festivos_ano = obtener_festivos_locales(actual.year)

    if (
        actual.weekday() < 5
        and str_actual not in festivos_ano
        and str_actual not in festivos_extra
    ):
      dias_contados += 1

  return actual


def obtener_tarifa_penalizacion(monto):
  if 25 <= monto <= 199.00:
    return 0.45
  elif 200.00 <= monto <= 399.00:
    return 0.60
  elif monto >= 400.00:
    return 0.90
  return 0.0


def calcular_calificacion(fallas):
  if fallas == 0:
    return "AA"
  elif fallas == 1:
    return "AB"
  elif fallas == 2:
    return "AC"
  else:
    return "AD"


def init_db():
  conn = get_conn()
  c = conn.cursor()
  c.execute(
      "CREATE TABLE IF NOT EXISTS clientes (codigo TEXT PRIMARY KEY, nombre"
      " TEXT, telefono TEXT, foto_url TEXT)"
  )
  c.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS foto_url TEXT;")
  c.execute("ALTER TABLE clientes ADD COLUMN IF NOT EXISTS telefono TEXT;")
  c.execute("""CREATE TABLE IF NOT EXISTS creditos 
    (id SERIAL PRIMARY KEY, codigo TEXT, num_credito TEXT, monto REAL, dias INTEGER, total REAL, cuota REAL, comision REAL, saldo REAL, fallas INTEGER DEFAULT 0, calificacion TEXT DEFAULT 'AA', fecha_inicio TEXT, fecha_fin TEXT, estado TEXT)""")
  c.execute("ALTER TABLE creditos ADD COLUMN IF NOT EXISTS num_credito TEXT;")
  c.execute(
      "ALTER TABLE creditos ADD COLUMN IF NOT EXISTS fallas INTEGER DEFAULT 0;"
  )
  c.execute(
      "ALTER TABLE creditos ADD COLUMN IF NOT EXISTS calificacion TEXT"
      " DEFAULT 'AA';"
  )
  c.execute("""CREATE TABLE IF NOT EXISTS abonos 
    (id SERIAL PRIMARY KEY, credito_id INTEGER, codigo TEXT, num_credito TEXT, num_cuota INTEGER, fecha TEXT, monto REAL, penalizacion REAL, saldo_restante REAL)""")
  c.execute("ALTER TABLE abonos ADD COLUMN IF NOT EXISTS num_cuota INTEGER;")
  c.execute(
      "CREATE TABLE IF NOT EXISTS festivos (fecha TEXT PRIMARY KEY,"
      " descripcion TEXT)"
  )
  conn.commit()
  c.close()
  conn.close()


init_db()


# --- FUNCIONES DE APOYO (BÚSQUEDA, SALDO, PAGO, FECHA) ---


def resolver_creditos_activos(c, identificador):
  """Busca créditos activos por num_credito exacto o por codigo de cliente."""
  ident = identificador.strip()
  c.execute(
      """
        SELECT cr.id, cr.codigo, COALESCE(cr.num_credito, cr.codigo),
               cr.monto, cr.dias, cr.cuota, cr.total, cr.saldo,
               COALESCE(cr.fallas, 0), COALESCE(cr.calificacion, 'AA'),
               cr.fecha_inicio, COALESCE(cr.fecha_fin, 'No calculada')
        FROM creditos cr
        WHERE cr.estado='ACTIVO'
          AND (UPPER(COALESCE(cr.num_credito, '')) = UPPER(%s)
               OR UPPER(cr.codigo) = UPPER(%s))
        ORDER BY cr.id ASC
        """,
      (ident, ident),
  )
  return c.fetchall()


def ejecutar_saldo_por_id(chat_id, cid, reply_to_msg=None):
  conn = get_conn()
  c = conn.cursor()
  c.execute(
      """
        SELECT cr.codigo, COALESCE(cr.num_credito, cr.codigo), cr.monto, cr.dias,
               cr.cuota, cr.total, cr.saldo, COALESCE(cr.fallas, 0),
               COALESCE(cr.calificacion, 'AA'), cr.fecha_inicio,
               COALESCE(cr.fecha_fin, 'No calculada'),
               cl.nombre, cl.telefono, cl.foto_url
        FROM creditos cr
        LEFT JOIN clientes cl ON cl.codigo = cr.codigo
        WHERE cr.id = %s
        """,
      (cid,),
  )
  row = c.fetchone()
  if not row:
    c.close()
    conn.close()
    bot.send_message(chat_id, "❌ No se encontró el crédito seleccionado.")
    return

  (
      codigo,
      num_credito,
      monto,
      dias,
      cuota,
      total,
      saldo_actual,
      fallas,
      calif,
      fecha_ini,
      fecha_venc,
      nombre,
      telefono,
      foto_url,
  ) = row

  c.execute(
      """
        SELECT fecha, COALESCE(monto, 0), COALESCE(penalizacion, 0),
               COALESCE(saldo_restante, 0), num_cuota
        FROM abonos
        WHERE credito_id = %s
        ORDER BY id ASC
        """,
      (cid,),
  )
  abonos = c.fetchall()
  c.close()
  conn.close()

  nombre_txt = f" — {nombre}" if nombre else ""
  tel_txt = f"📞 *Teléfono:* {telefono}\n" if telefono else ""

  msg = (
      f"📊 *ESTADO DE CUENTA: {codigo}{nombre_txt}*\n"
      f"🆔 *Crédito Activo:* `{num_credito}`\n"
      f"{tel_txt}\n"
      f"🗓️ *Inicio:* {fecha_ini} | *Vencimiento:* {fecha_venc}\n"
      f"💵 *Monto:* ${monto:.2f} \vert{} *Cuota:*${cuota:.2f} ({dias} días)\n"
      f"⭐ *Calificación:* *{calif}* ({fallas} fallas)\n"
      f"💰 *Total Crédito:* ${total:.2f}\n"
      f"🔴 *SALDO PENDIENTE: ${saldo_actual:.2f}*\n"
      f"-----------------------------------\n"
      f"📝 *HISTORIAL DE ABONOS:*\n"
  )

  if not abonos:
    msg += "_No hay abonos registrados en este crédito._\n"
  else:
    for idx, a in enumerate(abonos, start=1):
      f_pago, m_pago, pen_pago, s_pago, n_cuota = a
      cuota_num = n_cuota if n_cuota else idx
      pen_txt = f" (Mora: ${pen_pago:.2f})" if pen_pago > 0 else ""
      msg += (
          f"• *Cuota {cuota_num}/{dias}* `{f_pago}`: ${m_pago:.2f}{pen_txt} ➔"
          f" Queda: ${s_pago:.2f}\n"
      )

  if foto_url:
    try:
      bot.send_photo(chat_id, foto_url, caption=msg, parse_mode="Markdown")
      return
    except Exception:
      pass

  if reply_to_msg:
    bot.reply_to(reply_to_msg, msg, parse_mode="Markdown")
  else:
    bot.send_message(chat_id, msg, parse_mode="Markdown")


def ejecutar_pago_por_id(
    chat_id, cid, monto_abono, dias_retraso, reply_to_msg=None
):
  conn = get_conn()
  c = conn.cursor()
  c.execute(
      """
        SELECT cr.codigo, COALESCE(cr.num_credito, cr.codigo), cr.monto,
               cr.dias, cr.saldo, COALESCE(cr.fallas, 0),
               cl.nombre, cl.telefono
        FROM creditos cr
        LEFT JOIN clientes cl ON cl.codigo = cr.codigo
        WHERE cr.id = %s AND cr.estado = 'ACTIVO'
        """,
      (cid,),
  )
  row = c.fetchone()
  if not row:
    c.close()
    conn.close()
    bot.send_message(chat_id, "❌ Este crédito ya no está activo.")
    return

  (
      codigo,
      num_credito,
      monto_credito,
      dias_plazo,
      saldo_actual,
      fallas_actuales,
      nombre,
      telefono,
  ) = row

  # Contar abonos previos para asignar la cuota secuencial
  c.execute("SELECT COUNT(*) FROM abonos WHERE credito_id = %s", (cid,))
  num_cuota = c.fetchone()[0] + 1

  tarifa = obtener_tarifa_penalizacion(monto_credito)
  penalizacion_total = tarifa * dias_retraso
  nuevas_fallas = fallas_actuales + dias_retraso
  nueva_calificacion = calcular_calificacion(nuevas_fallas)
  nuevo_saldo = (saldo_actual + penalizacion_total) - monto_abono

  fecha_dt = ahora_sv()
  fecha_pago_str = format_fecha(fecha_dt)
  hora_str = fecha_dt.strftime("%H:%M")

  estado = "ACTIVO"
  if nuevo_saldo <= 0.001:
    nuevo_saldo = 0.0
    estado = "CANCELADO"

  c.execute(
      "UPDATE creditos SET saldo=%s, fallas=%s, calificacion=%s, estado=%s"
      " WHERE id=%s",
      (nuevo_saldo, nuevas_fallas, nueva_calificacion, estado, cid),
  )
  if estado == "CANCELADO":
    c.execute(
        "UPDATE creditos SET fecha_fin=%s WHERE id=%s", (fecha_pago_str, cid)
    )

  c.execute(
      """
        INSERT INTO abonos (credito_id, codigo, num_credito, num_cuota, fecha, monto, penalizacion, saldo_restante)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """,
      (
          cid,
          codigo,
          num_credito,
          num_cuota,
          fecha_pago_str,
          monto_abono,
          penalizacion_total,
          nuevo_saldo,
      ),
  )
  conn.commit()
  c.close()
  conn.close()

  cliente_linea = f"{codigo} - {nombre}" if nombre else codigo
  tel_linea = f"Tel: {telefono}\n" if telefono else ""
  mora_linea = (
      f"Mora ({dias_retraso} d):   ${penalizacion_total:.2f}\n"
      if dias_retraso > 0
      else ""
  )

  finiquito_txt = ""
  if estado == "CANCELADO":
    finiquito_txt = (
        "\n================================\n"
        "  *** FINIQUITO Y CANCELACION ***\n"
        "Se declara que el credito arriba\n"
        "detallado ha sido CANCELADO EN SU\n"
        "TOTALIDAD, no adeudando saldo alguno\n"
        "a la fecha de este comprobante.\n"
        "================================\n"
    )

  recibo = (
      "```text\n"
      "       PRODESA - COMPROBANTE\n"
      "================================\n"
      f"Fecha: {fecha_pago_str}  Hora: {hora_str}\n"
      f"Cliente: {cliente_linea}\n"
      f"{tel_linea}"
      f"Credito: {num_credito}\n"
      f"Cuota:   {num_cuota} de {dias_plazo}\n"
      "--------------------------------\n"
      f"Saldo ant.:  ${saldo_actual:.2f}\n"
      f"{mora_linea}"
      f"Abono hoy:   ${monto_abono:.2f}\n"
      f"Nuevo saldo: ${nuevo_saldo:.2f}\n"
      f"Calif.:      {nueva_calificacion} ({nuevas_fallas} fallas)\n"
      f"{finiquito_txt}"
      "--------------------------------\n"
      "     Gracias por su pago\n"
      "```"
  )

  if reply_to_msg:
    bot.reply_to(reply_to_msg, recibo, parse_mode="Markdown")
  else:
    bot.send_message(chat_id, recibo, parse_mode="Markdown")


def ejecutar_fecha_por_id(chat_id, cid, dt_nueva, reply_to_msg=None):
  nueva_fecha_str = format_fecha(dt_nueva)
  conn = get_conn()
  c = conn.cursor()
  c.execute(
      "SELECT COALESCE(num_credito, codigo), dias FROM creditos WHERE id=%s",
      (cid,),
  )
  row = c.fetchone()
  if not row:
    c.close()
    conn.close()
    bot.send_message(chat_id, "❌ Crédito no encontrado.")
    return

  num_credito, dias = row
  c.execute("SELECT fecha FROM festivos")
  festivos_extra = [r[0] for r in c.fetchall()]

  dt_venc = calcular_vencimiento(dt_nueva, dias, festivos_extra)
  venc_str = format_fecha(dt_venc)

  c.execute(
      "UPDATE creditos SET fecha_inicio=%s, fecha_fin=%s WHERE id=%s",
      (nueva_fecha_str, venc_str, cid),
  )
  conn.commit()
  c.close()
  conn.close()

  msg = (
      f"📅 *FECHA CORREGIDA*\n\n"
      f"🆔 *Crédito:* `{num_credito}`\n"
      f"🗓️ *Nueva Fecha Inicio:* {nueva_fecha_str}\n"
      f"🏁 *Nuevo Vencimiento:* {venc_str}"
  )
  if reply_to_msg:
    bot.reply_to(reply_to_msg, msg, parse_mode="Markdown")
  else:
    bot.send_message(chat_id, msg, parse_mode="Markdown")


def enviar_selector_creditos(
    chat_id, reply_to_msg, creditos, accion, extra_data
):
  """Muestra botones para elegir entre múltiples créditos activos."""
  markup = InlineKeyboardMarkup()
  for cr in creditos:
    cid, cod, num_cred, monto, dias, cuota, total, saldo = cr[:8]
    op_key = f"{accion}_{cid}_{int(time.time() * 1000) % 100000}"
    pending_ops[op_key] = {
        "accion": accion,
        "cid": cid,
        "extra": extra_data,
    }
    btn_txt = f"{num_cred} | Saldo: ${saldo:.2f} (Cuota ${cuota:.2f})"
    markup.add(InlineKeyboardButton(btn_txt, callback_data=f"op:{op_key}"))

  texto = (
      f"🔀 El cliente *{creditos[0][1]}* tiene *{len(creditos)} créditos"
      " activos*.\nSelecciona a cuál deseas aplicar la operación:"
  )
  bot.reply_to(reply_to_msg, texto, reply_markup=markup, parse_mode="Markdown")


# --- AUTOCOMPLETADO EN TIEMPO REAL (INLINE MODE) ---


@bot.inline_handler(lambda query: True)
def inline_buscar_cliente(inline_query):
  q = inline_query.query.strip()
  conn = get_conn()
  c = conn.cursor()

  if not q:
    c.execute(
        "SELECT codigo, COALESCE(nombre, 'Sin nombre'), COALESCE(telefono, '')"
        " FROM clientes ORDER BY codigo ASC LIMIT 10"
    )
  else:
    like_q = f"%{q}%"
    c.execute(
        """
            SELECT codigo, COALESCE(nombre, 'Sin nombre'), COALESCE(telefono, '')
            FROM clientes
            WHERE UPPER(codigo) LIKE UPPER(%s)
               OR UPPER(COALESCE(nombre, '')) LIKE UPPER(%s)
               OR COALESCE(telefono, '') LIKE %s
            ORDER BY codigo ASC
            LIMIT 15
            """,
        (like_q, like_q, like_q),
    )

  clientes = c.fetchall()
  resultados = []

  for cod, nom, tel in clientes:
    c.execute(
        "SELECT COALESCE(num_credito, codigo), saldo FROM creditos WHERE"
        " codigo=%s AND estado='ACTIVO' ORDER BY id ASC",
        (cod,),
    )
    activos = c.fetchall()
    if activos:
      resumen_cred = " | ".join([f"{nc}: ${s:.2f}" for nc, s in activos])
    else:
      resumen_cred = "Sin créditos activos"

    desc = f"{resumen_cred}"
    if tel:
      desc = f"Tel: {tel} • {desc}"

    texto_salida = (
        f"👤 *{cod}* — {nom}\n"
        f"{f'📞 Tel: {tel}' + chr(10) if tel else ''}"
        f"📌 Activos: {resumen_cred}\n\n"
        f"Comandos rápidos:\n`/saldo {cod}`\n`/pago {cod} MONTO`"
    )

    resultados.append(
        InlineQueryResultArticle(
            id=cod,
            title=f"{cod} — {nom}",
            description=desc,
            input_message_content=InputTextMessageContent(
                texto_salida, parse_mode="Markdown"
            ),
        )
    )

  c.close()
  conn.close()
  bot.answer_inline_query(inline_query.id, resultados, cache_time=1)


# --- MANEJADOR DE BOTONES (MÚLTIPLES CRÉDITOS) ---


@bot.callback_query_handler(func=lambda call: call.data.startswith("op:"))
def handle_op_callback(call):
  op_key = call.data[3:]
  data = pending_ops.pop(op_key, None)

  if not data:
    bot.answer_callback_query(
        call.id, "Esta selección expiró. Vuelve a enviar el comando."
    )
    return

  bot.answer_callback_query(call.id, "Procesando...")
  try:
    bot.edit_message_reply_markup(
        call.message.chat.id, call.message.message_id, reply_markup=None
    )
  except Exception:
    pass

  accion = data["accion"]
  cid = data["cid"]
  extra = data["extra"]

  if accion == "saldo":
    ejecutar_saldo_por_id(call.message.chat.id, cid)
  elif accion == "pago":
    ejecutar_pago_por_id(
        call.message.chat.id, cid, extra["monto"], extra["retraso"]
    )
  elif accion == "fecha":
    ejecutar_fecha_por_id(call.message.chat.id, cid, extra["dt_nueva"])


# --- COMANDOS DEL BOT ---


@bot.message_handler(commands=["start", "help"])
def send_welcome(m):
  texto = (
      "🤖 *PRODESA BOT - SISTEMA DE CRÉDITOS*\n\n"
      "🔎 *AUTOCOMPLETAR:* Escribe `@usuario_del_bot` seguido de código, nombre"
      " o teléfono.\n"
      "🔹 *BUSCAR:* `/buscar TEXTO`\n"
      "🔹 *GUARDAR CLIENTE:* `/cliente CODIGO NOMBRE [TELEFONO]`\n"
      "🔹 *CREAR CRÉDITO:* `/nuevo CODIGO MONTO PLAZO CUOTA [FECHA_INICIO]`\n"
      "🔹 *ESTADO DE CUENTA:* `/saldo CODIGO` o `/saldo NUM_CREDITO`\n"
      "🔹 *PAGO/ABONO:* `/pago CODIGO MONTO [DIAS_RETRASO]`\n"
      "🔹 *ASIGNAR FOTO:* Adjunta una foto con `/foto CODIGO`\n"
      "🔹 *HISTORIAL CREDITICIO:* `/historial CODIGO`\n"
      "🔹 *REPORTE DIARIO:* `/reporte` o `/reporte 29 10 2026`\n"
      "🔹 *CORREGIR FECHA:* `/fecha CODIGO 28 10 2026`\n"
      "🔹 *EDITAR:* `/editar CODIGO MONTO PLAZO CUOTA`\n"
      "🔹 *BORRAR:* `/eliminar CODIGO`"
  )
  bot.reply_to(m, texto, parse_mode="Markdown")


@bot.message_handler(commands=["cliente"])
def guardar_cliente(m):
  try:
    p = m.text.split()
    if len(p) < 3:
      bot.reply_to(
          m,
          "Usa: `/cliente CODIGO NOMBRE [TELEFONO]`\nEjemplo: `/cliente EAF01"
          " Juan Pérez 7777-8888`",
          parse_mode="Markdown",
      )
      return

    codigo = p[1].upper()
    resto = p[2:]

    # Si el último elemento tiene al menos 7 dígitos, lo tomamos como teléfono
    ultimo = resto[-1]
    solo_digitos = "".join(ch for ch in ultimo if ch.isdigit())
    if len(solo_digitos) >= 7 and len(resto) >= 2:
      telefono = ultimo
      nombre = " ".join(resto[:-1])
    else:
      telefono = None
      nombre = " ".join(resto)

    conn = get_conn()
    c = conn.cursor()
    if telefono:
      c.execute(
          """
                INSERT INTO clientes (codigo, nombre, telefono)
                VALUES (%s, %s, %s)
                ON CONFLICT (codigo) DO UPDATE SET
                    nombre = EXCLUDED.nombre,
                    telefono = EXCLUDED.telefono
                """,
          (codigo, nombre, telefono),
      )
    else:
      c.execute(
          """
                INSERT INTO clientes (codigo, nombre)
                VALUES (%s, %s)
                ON CONFLICT (codigo) DO UPDATE SET
                    nombre = EXCLUDED.nombre
                """,
          (codigo, nombre),
      )
    conn.commit()
    c.close()
    conn.close()

    tel_msg = f"\n📞 *Teléfono:* {telefono}" if telefono else ""
    bot.reply_to(
        m,
        f"✅ *CLIENTE GUARDADO*\n\n🆔 *Código:* `{codigo}`\n👤 *Nombre:*"
        f" {nombre}{tel_msg}",
        parse_mode="Markdown",
    )
  except Exception as e:
    bot.reply_to(m, f"❌ Error al guardar cliente: {str(e)}")


@bot.message_handler(commands=["buscar"])
def buscar_clientes(m):
  try:
    partes = m.text.split(maxsplit=1)
    if len(partes) < 2:
      bot.reply_to(
          m,
          "Usa: `/buscar TEXTO` (código, nombre o teléfono)",
          parse_mode="Markdown",
      )
      return

    q = f"%{partes[1].strip()}%"
    conn = get_conn()
    c = conn.cursor()
    c.execute(
        """
            SELECT codigo, COALESCE(nombre, 'Sin nombre'), COALESCE(telefono, '')
            FROM clientes
            WHERE UPPER(codigo) LIKE UPPER(%s)
               OR UPPER(COALESCE(nombre, '')) LIKE UPPER(%s)
               OR COALESCE(telefono, '') LIKE %s
            ORDER BY codigo ASC
            LIMIT 15
            """,
        (q, q, q),
    )
    filas = c.fetchall()

    if not filas:
      c.close()
      conn.close()
      bot.reply_to(
          m,
          f"❌ No se encontraron clientes que coincidan con `{partes[1]}`.",
          parse_mode="Markdown",
      )
      return

    msg = f"🔎 *RESULTADOS PARA '{partes[1]}':*\n\n"
    for cod, nom, tel in filas:
      c.execute(
          "SELECT COALESCE(num_credito, codigo), saldo FROM creditos WHERE"
          " codigo=%s AND estado='ACTIVO'",
          (cod,),
      )
      activos = c.fetchall()
      activos_txt = (
          ", ".join([f"{nc} (${s:.2f})" for nc, s in activos])
          if activos
          else "Sin activos"
      )
      tel_txt = f" | 📞 {tel}" if tel else ""
      msg += (
          f"• `{cod}` — {nom}{tel_txt}\n  Activos: {activos_txt}\n"
          f"  Ver: `/saldo {cod}`\n"
      )

    c.close()
    conn.close()
    bot.reply_to(m, msg, parse_mode="Markdown")
  except Exception as e:
    bot.reply_to(m, f"❌ Error al buscar: {str(e)}")


@bot.message_handler(commands=["historial"])
def historial_cliente(m):
  try:
    p = m.text.split()
    if len(p) < 2:
      bot.reply_to(m, "Usa: `/historial CODIGO`", parse_mode="Markdown")
      return

    codigo = p[1]
    conn = get_conn()
    c = conn.cursor()

    c.execute(
        "SELECT COALESCE(num_credito, codigo), monto, fecha_inicio,"
        " COALESCE(fecha_fin, 'Pendiente'), COALESCE(fallas, 0),"
        " COALESCE(calificacion, 'AA'), estado FROM creditos WHERE"
        " UPPER(codigo)=UPPER(%s) ORDER BY id ASC",
        (codigo,),
    )
    filas = c.fetchall()

    if not filas:
      bot.reply_to(
          m, f"❌ No existen registros de créditos para el cliente {codigo}."
      )
      c.close()
      conn.close()
      return

    msg = f"📜 *HISTORIAL CREDITICIO GENERAL DE {codigo.upper()}*\n\n"
    for f in filas:
      num_cred, monto, f_ini, f_fin, fallas, calif, estado = f
      estado_icon = "🟢" if estado == "ACTIVO" else "✅"
      msg += (
          f"{estado_icon} *Crédito:* `{num_cred}`\n"
          f"• Monto: ${monto:.2f}\n"
          f"• Período: {f_ini} al {f_fin}\n"
          f"• Fallas: {fallas} | Calificación: *{calif}*\n"
          f"• Estado: {estado}\n"
          f"-----------------------------------\n"
      )

    bot.reply_to(m, msg, parse_mode="Markdown")
    c.close()
    conn.close()
  except Exception as e:
    bot.reply_to(
        m, f"❌ Error al consultar historial: {str(e)}", parse_mode="Markdown"
    )


@bot.message_handler(content_types=["photo"])
def recibir_foto_adjunta(m):
  try:
    caption = m.caption.strip() if m.caption else ""
    if caption.startswith("/foto"):
      p = caption.split()
      if len(p) > 1:
        codigo = p[1].upper()
        file_id = m.photo[-1].file_id

        conn = get_conn()
        c = conn.cursor()
        c.execute(
            "INSERT INTO clientes (codigo, foto_url) VALUES (%s, %s) ON"
            " CONFLICT (codigo) DO UPDATE SET foto_url = EXCLUDED.foto_url",
            (codigo, file_id),
        )
        conn.commit()
        c.close()
        conn.close()

        bot.reply_to(
            m,
            f"🖼️ Foto guardada con éxito para el cliente *{codigo}*.",
            parse_mode="Markdown",
        )
      else:
        bot.reply_to(
            m,
            "⚠️ Indica el código del cliente. Ejemplo: `/foto AEMR3930`",
            parse_mode="Markdown",
        )
  except Exception as e:
    bot.reply_to(m, f"❌ Error al guardar la foto: {str(e)}")


@bot.message_handler(commands=["foto"])
def guardar_foto_url(m):
  try:
    p = m.text.split()
    codigo, url = p[1].upper(), p[2]

    conn = get_conn()
    c = conn.cursor()
    c.execute(
        "INSERT INTO clientes (codigo, foto_url) VALUES (%s, %s) ON CONFLICT"
        " (codigo) DO UPDATE SET foto_url = EXCLUDED.foto_url",
        (codigo, url),
    )
    conn.commit()
    c.close()
    conn.close()

    bot.reply_to(
        m,
        f"🖼️ Foto asignada con éxito al cliente *{codigo}*.",
        parse_mode="Markdown",
    )
  except Exception:
    bot.reply_to(
        m,
        "Usa:\n1. Adjuntar foto con texto: `/foto CODIGO`\n2. O enlace:"
        " `/foto CODIGO URL`",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["saldo"])
def saldo(m):
  try:
    p = m.text.split()
    if len(p) < 2:
      bot.reply_to(m, "Usa: `/saldo CODIGO`", parse_mode="Markdown")
      return

    identificador = p[1]
    conn = get_conn()
    c = conn.cursor()
    creditos = resolver_creditos_activos(c, identificador)
    c.close()
    conn.close()

    if not creditos:
      bot.reply_to(
          m, f"❌ *{identificador}* no tiene crédito activo.", parse_mode="Markdown"
      )
      return

    if len(creditos) == 1:
      ejecutar_saldo_por_id(m.chat.id, creditos[0][0], reply_to_msg=m)
    else:
      enviar_selector_creditos(m.chat.id, m, creditos, "saldo", {})
  except Exception as e:
    bot.reply_to(
        m, f"❌ Error al consultar saldo: {str(e)}", parse_mode="Markdown"
    )


@bot.message_handler(commands=["nuevo"])
def nuevo(m):
  try:
    p = m.text.split()
    codigo, monto, dias, cuota = (
        p[1].upper(),
        float(p[2]),
        int(p[3]),
        float(p[4]),
    )
    dt_inicio = parse_fecha(" ".join(p[5:])) if len(p) > 4 else ahora_sv()
    fecha_inicio_str = format_fecha(dt_inicio)

    conn = get_conn()
    c = conn.cursor()

    c.execute(
        "SELECT COUNT(*) FROM creditos WHERE UPPER(codigo)=UPPER(%s)", (codigo,)
    )
    conteo = c.fetchone()[0] + 1
    num_credito = f"{codigo}-{conteo}"

    c.execute("SELECT fecha FROM festivos")
    festivos_extra = [r[0] for r in c.fetchall()]

    dt_vencimiento = calcular_vencimiento(dt_inicio, dias, festivos_extra)
    fecha_vencimiento_str = format_fecha(dt_vencimiento)

    comision = monto * 0.04
    total = (cuota * dias) + comision

    c.execute(
        "INSERT INTO clientes (codigo) VALUES (%s) ON CONFLICT DO NOTHING",
        (codigo,),
    )
    c.execute(
        "INSERT INTO creditos (codigo, num_credito, monto, dias, total, cuota,"
        " comision, saldo, fallas, calificacion, fecha_inicio, fecha_fin,"
        " estado) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            codigo,
            num_credito,
            monto,
            dias,
            total,
            cuota,
            comision,
            total,
            0,
            "AA",
            fecha_inicio_str,
            fecha_vencimiento_str,
            "ACTIVO",
        ),
    )
    conn.commit()
    c.close()
    conn.close()

    tarifa_penalizacion = obtener_tarifa_penalizacion(monto)

    bot.reply_to(
        m,
        f"✅ *CRÉDITO CREADO*\n\n"
        f"🆔 *N° de Crédito:* `{num_credito}`\n"
        f"👤 *Cliente:* {codigo}\n"
        f"💵 *Monto:* ${monto:.2f}\n"
        f"📅 *Inicio:* {fecha_inicio_str}\n"
        f"🏁 *Vencimiento:* {fecha_vencimiento_str}\n"
        f"⏱️ *Plazo (L-V):* {dias} días hábiles\n"
        f"💲 *Cuota diaria:* ${cuota:.2f}\n"
        f"💰 *Total a pagar:* ${total:.2f}\n"
        f"⭐ *Calificación inicial:* AA\n"
        f"⚠️ *Penalización por mora:* ${tarifa_penalizacion:.2f}/día no pagado",
        parse_mode="Markdown",
    )
  except Exception:
    bot.reply_to(
        m,
        "Usa: `/nuevo CODIGO MONTO PLAZO CUOTA [DD MM YYYY]`",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["pago", "abono"])
def pago(m):
  try:
    p = m.text.split()
    identificador = p[1]
    monto_abono = float(p[2])
    dias_retraso = int(p[3]) if len(p) > 3 else 0

    conn = get_conn()
    c = conn.cursor()
    creditos = resolver_creditos_activos(c, identificador)
    c.close()
    conn.close()

    if not creditos:
      bot.reply_to(m, f"❌ {identificador} no tiene crédito activo.")
      return

    if len(creditos) == 1:
      ejecutar_pago_por_id(
          m.chat.id, creditos[0][0], monto_abono, dias_retraso, reply_to_msg=m
      )
    else:
      enviar_selector_creditos(
          m.chat.id,
          m,
          creditos,
          "pago",
          {"monto": monto_abono, "retraso": dias_retraso},
      )
  except Exception:
    bot.reply_to(
        m, "Usa: `/pago CODIGO MONTO [DIAS_SIN_PAGAR]`", parse_mode="Markdown"
    )


@bot.message_handler(commands=["reporte"])
def reporte_diario(m):
  try:
    p = m.text.split()
    if len(p) > 1:
      fecha_consulta = format_fecha(parse_fecha(" ".join(p[1:])))
    else:
      fecha_consulta = format_fecha(ahora_sv())

    conn = get_conn()
    c = conn.cursor()
    c.execute(
        """
            SELECT codigo, monto, COALESCE(penalizacion, 0),
                   COALESCE(saldo_restante, 0), COALESCE(num_credito, codigo),
                   num_cuota
            FROM abonos
            WHERE fecha LIKE %s
            ORDER BY id ASC
            """,
        (f"{fecha_consulta}%",),
    )
    filas = c.fetchall()
    c.close()
    conn.close()

    if not filas:
      bot.reply_to(
          m,
          f"📅 *REPORTE DE COBROS ({fecha_consulta})*\n\n_No se registraron"
          " cobros en esta fecha._",
          parse_mode="Markdown",
      )
      return

    total_cobrado = 0.0
    total_pen = 0.0

    msg = f"📅 *REPORTE DIARIO DE CARTERA ({fecha_consulta})*\n\n"
    for f in filas:
      cod, monto, pen, s_rest, num_cred, n_cuota = f
      monto_val = float(monto) if monto else 0.0
      pen_val = float(pen) if pen else 0.0
      s_rest_val = float(s_rest) if s_rest else 0.0

      total_cobrado += monto_val
      total_pen += pen_val

      cuota_txt = f" [C{n_cuota}]" if n_cuota else ""
      mora_txt = f" (Mora: ${pen_val:.2f})" if pen_val > 0 else ""
      msg += (
          f"👤 `{num_cred}`{cuota_txt} ({cod}): ${monto_val:.2f}{mora_txt} |"
          f" Queda: ${s_rest_val:.2f}\n"
      )

    msg += "\n-----------------------------------\n"
    msg += f"💵 *TOTAL COBRADO:* ${total_cobrado:.2f}\n"
    if total_pen > 0:
      msg += f"⚠️ *TOTAL PENALIZACIONES:* ${total_pen:.2f}\n"

    bot.reply_to(m, msg, parse_mode="Markdown")
  except Exception as e:
    bot.reply_to(
        m,
        f"❌ Error al consultar el reporte: {str(e)}",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["fecha"])
def editar_fecha(m):
  try:
    p = m.text.split()
    identificador = p[1]
    dt_nueva = parse_fecha(" ".join(p[2:]))

    conn = get_conn()
    c = conn.cursor()
    creditos = resolver_creditos_activos(c, identificador)
    c.close()
    conn.close()

    if not creditos:
      bot.reply_to(
          m, f"❌ Código {identificador} no existe o no está activo."
      )
      return

    if len(creditos) == 1:
      ejecutar_fecha_por_id(
          m.chat.id, creditos[0][0], dt_nueva, reply_to_msg=m
      )
    else:
      enviar_selector_creditos(
          m.chat.id, m, creditos, "fecha", {"dt_nueva": dt_nueva}
      )
  except Exception:
    bot.reply_to(m, "Usa: `/fecha CODIGO DD MM YYYY`", parse_mode="Markdown")


@bot.message_handler(commands=["editar"])
def editar(m):
  try:
    p = m.text.split()
    codigo, monto, dias, cuota = p[1], float(p[2]), int(p[3]), float(p[4])

    conn = get_conn()
    c = conn.cursor()
    c.execute(
        "SELECT id, COALESCE(num_credito, codigo), fecha_inicio FROM creditos"
        " WHERE (UPPER(codigo)=UPPER(%s) OR UPPER(COALESCE(num_credito,"
        " ''))=UPPER(%s)) AND estado='ACTIVO' ORDER BY id DESC LIMIT 1",
        (codigo, codigo),
    )
    row = c.fetchone()

    if not row:
      bot.reply_to(m, "Código no existe")
      c.close()
      conn.close()
      return

    cid, num_credito, fecha_ini_str = row
    dt_ini = parse_fecha(fecha_ini_str)

    c.execute("SELECT fecha FROM festivos")
    festivos_extra = [r[0] for r in c.fetchall()]

    dt_venc = calcular_vencimiento(dt_ini, dias, festivos_extra)
    venc_str = format_fecha(dt_venc)

    comision = monto * 0.04
    total = (cuota * dias) + comision

    c.execute(
        "UPDATE creditos SET monto=%s, dias=%s, cuota=%s, comision=%s,"
        " total=%s, saldo=%s, fecha_fin=%s WHERE id=%s",
        (monto, dias, cuota, comision, total, total, venc_str, cid),
    )
    conn.commit()
    c.close()
    conn.close()

    bot.reply_to(
        m,
        f"✏️ *CRÉDITO EDITADO*\n\n🆔 *Crédito:* `{num_credito}`\n💵 *Monto:*"
        f" ${monto:.2f}\n⏱️ *Plazo (L-V):* {dias} días\n💲 *Cuota:*"
        f" ${cuota:.2f}\n💰 *Nuevo Total:* ${total:.2f}\n🏁 *Vencimiento"
        f" ajustado:* {venc_str}",
        parse_mode="Markdown",
    )
  except Exception:
    bot.reply_to(
        m, "Usa: `/editar CODIGO MONTO PLAZO CUOTA`", parse_mode="Markdown"
    )


@bot.message_handler(commands=["eliminar"])
def eliminar(m):
  try:
    p = m.text.split()
    codigo = p[1]

    conn = get_conn()
    c = conn.cursor()
    c.execute(
        "SELECT id, COALESCE(num_credito, codigo) FROM creditos WHERE"
        " (UPPER(codigo)=UPPER(%s) OR UPPER(COALESCE(num_credito,"
        " ''))=UPPER(%s)) AND estado='ACTIVO' ORDER BY id DESC LIMIT 1",
        (codigo, codigo),
    )
    row = c.fetchone()

    if not row:
      bot.reply_to(m, "Código no existe")
      c.close()
      conn.close()
      return

    cid, num_credito = row
    c.execute("DELETE FROM abonos WHERE credito_id=%s", (cid,))
    c.execute("DELETE FROM creditos WHERE id=%s", (cid,))
    conn.commit()
    c.close()
    conn.close()
    bot.reply_to(m, f"🗑️ Crédito `{num_credito}` eliminado correctamente.")
  except Exception:
    bot.reply_to(m, "Usa: `/eliminar CODIGO`", parse_mode="Markdown")


if __name__ == "__main__":
  print("Bot corriendo...")
  try:
    bot.remove_webhook()
  except Exception:
    pass
  bot.infinity_polling(
      none_stop=True, interval=1, timeout=20, long_polling_timeout=20
  )
