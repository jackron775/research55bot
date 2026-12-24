from __future__ import annotations

import html
import logging
import os
import re
import secrets
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from search import SearchResult, Searcher, Votes, norm

PAGE = 4
TTL = 20 * 60
MAX_STATES = 400
EXPECTED_USERNAME = 'research55bot'
LOG = logging.getLogger('research55')

COPY = {
    'ar': dict(start='أرسل موضوعًا أو اسم قناة أو ‎@معرّف للبحث في القنوات العامة. مثال: تعلّم الإنجليزية أو الفلك.',
               help='أرسل موضوعًا أو اسم قناة أو ‎@معرّف. أبحث في فهارس عامة، وأطابق العنوان والوصف والمرادفات لبعض المواضيع. لا أبحث في القنوات الخاصة، والنتائج ليست شاملة. أعداد المشتركين من الفهارس وقد تكون قديمة.\n\nأرسل كلمات عامة فقط: تُمرّر عبارات البحث إلى الفهارس الخارجية ولا نحفظها في قاعدة البيانات. زر «مفيدة» يسجل عدّادًا للقناة دون تخزين هويتك.\n\nاللغة: /en أو /ar',
               bad='أرسل عبارة بحث من حرفين إلى 100 حرف، بدون رابط أو معلومات شخصية.',
               wait='انتظر قليلًا قبل إرسال بحث جديد.',
               pending='جارٍ البحث في الفهارس العامة…',
               offline='تعذّر الوصول إلى فهارس البحث الآن. جرّب بعد قليل.',
               empty='ما لقيت قنوات مطابقة في الفهارس المتاحة. جرّب كلمة أقصر أو اسمًا بالإنجليزية.',
               partial='تعذّر الوصول إلى أحد مصادر البحث؛ النتائج قد تكون ناقصة.',
               results='قنوات عامة', members='مشترك', unknown='العدد غير متاح',
               note='الأعداد من الفهارس وقد تكون قديمة.', prev='⬅ السابقة', next='التالية ➡',
               useful='مفيدة', voted='حُسب صوتك.', repeat='سبق أن صوّت في هذه الجلسة.',
               expired='انتهت صلاحية القائمة. أرسل بحثًا جديدًا.'),
    'en': dict(start='Send a topic, channel name, or @username to search public Telegram channels. Try astronomy or learning English.',
               help='Send a topic, channel name, or @username. I search public indexes and match titles, descriptions, and some topic synonyms. Private channels are excluded, and results are not exhaustive. Counts come from indexes and may be out of date.\n\nSend general keywords only: search terms go to the external indexes and are not stored in the bot database. Helpful votes store a channel total, not your identity.\n\nLanguage: /en or /ar',
               bad='Send a search of 2 to 100 characters without a link or personal information.',
               wait='Wait a moment before sending another search.', pending='Searching public indexes…',
               offline='Search indexes are unavailable right now. Try again in a moment.',
               empty='No matching channels were found in the available indexes. Try a shorter or alternate term.',
               partial='One source did not respond; results may be incomplete.',
               results='Public channels', members='subscribers', unknown='count unavailable',
               note='Indexed counts may be out of date.', prev='⬅ Previous', next='Next ➡',
               useful='Helpful', voted='Vote counted.', repeat='Already voted in this session.',
               expired='This list has expired. Send a new search.'),
}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@dataclass
class Menu:
    nonce: str
    result: SearchResult
    expires: float
    page: int = 0
    voted: set[str] = field(default_factory=set)


@dataclass
class Session:
    lang: str = 'ar'
    next_query: float = 0
    active: bool = False
    menu: Menu | None = None


def session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Session:
    store: OrderedDict[int, Session] = context.bot_data['sessions']
    uid = update.effective_user.id
    if uid not in store:
        store[uid] = Session()
        if len(store) > MAX_STATES:
            store.popitem(last=False)
    store.move_to_end(uid)
    return store[uid]


def format_page(menu: Menu, lang: str) -> tuple[str, InlineKeyboardMarkup]:
    d = COPY[lang]
    pages = (len(menu.result.channels) + PAGE - 1) // PAGE
    begin = menu.page * PAGE
    lines = [f'<b>{d["results"]} · {menu.page + 1}/{pages}</b>']
    votes = []
    for idx, hit in enumerate(menu.result.channels[begin:begin + PAGE], begin):
        count = (f'{hit.count:,} {d["members"]}' if hit.count is not None else d['unknown'])
        lines.append(f'{idx + 1}. <a href="https://t.me/{hit.handle}">{html.escape(hit.title)}</a>\n@{hit.handle} · {count}')
        votes.append(InlineKeyboardButton(f'{"✓" if hit.handle in menu.voted else "👍"} {idx + 1}',
                                          callback_data=f'v:{menu.nonce}:{idx}'))
    lines.append(f'<i>{d["note"]} 👍 {d["useful"]}</i>')
    if menu.result.partial:
        lines.append(d['partial'])
    nav = []
    if menu.page:
        nav.append(InlineKeyboardButton(d['prev'], callback_data=f'p:{menu.nonce}:{menu.page - 1}'))
    if menu.page + 1 < pages:
        nav.append(InlineKeyboardButton(d['next'], callback_data=f'p:{menu.nonce}:{menu.page + 1}'))
    return '\n\n'.join(lines), InlineKeyboardMarkup([votes] + ([nav] if nav else []))


async def commands(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s = session(update, context)
    command = update.effective_message.text.split()[0].split('@')[0].lower().lstrip('/')
    if command in ('ar', 'en'):
        s.lang = command
    d = COPY[s.lang]
    await update.effective_message.reply_text(d['help'] if command == 'help' else d['start'] + '\n\n/help · /en · /ar')


def valid_query(q: str) -> bool:
    if not 2 <= len(q) <= 100 or len(norm(q)) < 2:
        return False
    if re.search(r'https?://|t\.me/|telegram\.me/|\b\d{6,}(?::\S+)?\b|\S+@\S+\.\S+', q, re.I):
        return False
    return True


async def search_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    s = session(update, context)
    d = COPY[s.lang]
    msg = update.effective_message
    now = time.monotonic()
    if s.active or now < s.next_query:
        await msg.reply_text(d['wait'])
        return
    s.next_query = now + 3.5
    query = ' '.join(msg.text.split())
    if not valid_query(query):
        await msg.reply_text(d['bad'])
        return
    s.active = True
    s.menu = None
    try:
        progress = await msg.reply_text(d['pending'])
        result = await context.bot_data['searcher'].search(query)
        if not result.channels:
            message = d['offline'] if result.offline else d['empty'] + ('\n' + d['partial'] if result.partial else '')
            await progress.edit_text(message)
            return
        s.menu = Menu(secrets.token_hex(6), result, time.monotonic() + TTL)
        text, markup = format_page(s.menu, s.lang)
        await progress.edit_text(text=text, parse_mode='HTML', reply_markup=markup, link_preview_options=NO_PREVIEW)
    finally:
        s.active = False


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cb = update.callback_query
    if update.effective_chat is None or update.effective_chat.type != 'private':
        await cb.answer()
        return
    s = session(update, context)
    d = COPY[s.lang]
    action, nonce, raw_idx = cb.data.split(':')
    idx = int(raw_idx)
    menu = s.menu
    if menu is None or time.monotonic() >= menu.expires or menu.nonce != nonce:
        await cb.answer(d['expired'], show_alert=True)
        return
    total = len(menu.result.channels)
    if action == 'p' and idx < (total + PAGE - 1) // PAGE:
        if menu.page == idx:
            await cb.answer()
            return
        menu.page = idx
        await cb.answer()
    elif action == 'v' and idx < total:
        ch = menu.result.channels[idx]
        if ch.handle in menu.voted:
            await cb.answer(d['repeat'])
            return
        # Also limit persistent ballot writes per session; results are based mainly on text relevance.
        if len(menu.voted) >= 8:
            await cb.answer(d['wait'])
            return
        context.bot_data['votes'].add(ch.handle)
        menu.voted.add(ch.handle)
        await cb.answer(d['voted'])
    else:
        await cb.answer()
        return
    text, markup = format_page(menu, s.lang)
    await cb.edit_message_text(text=text, parse_mode='HTML', reply_markup=markup, link_preview_options=NO_PREVIEW)


async def init(app: Application) -> None:
    if app.bot.username.casefold() != EXPECTED_USERNAME:
        raise RuntimeError('Bot identity check did not match the expected public username.')
    votes = Votes(os.environ.get('VOTE_DB_PATH', '/tmp/research55/votes.sqlite3'))
    client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                               timeout=httpx.Timeout(3.5), limits=httpx.Limits(max_connections=10))
    app.bot_data.update(sessions=OrderedDict(), votes=votes, client=client, searcher=Searcher(client, votes))
    await app.bot.set_my_commands([BotCommand('start', 'ابدأ البحث'), BotCommand('help', 'طريقة الاستخدام والخصوصية'),
                                    BotCommand('ar', 'العربية'), BotCommand('en', 'English')])
    LOG.info('Bot identity verified, starting polling.')


async def shutdown(app: Application) -> None:
    if client := app.bot_data.get('client'):
        await client.aclose()
    if votes := app.bot_data.get('votes'):
        votes.close()


async def error(_update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Keep tokens, Telegram update bodies, and third-party query URLs out of logs.
    LOG.warning('Telegram update did not finish: %s', type(context.error).__name__)


def verify_identity(token: str) -> bool:
    """Check the public bot identity without starting polling or changing bot state."""
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = client.post(f'https://api.telegram.org/bot{token}/getMe')
            data = response.json()
        result = data.get('result', {})
        if (response.is_success and data.get('ok') is True and result.get('is_bot') is True
                and result.get('username', '').casefold() == EXPECTED_USERNAME):
            print('Verified: @' + result['username'])
            return True
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    LOG.error('Telegram did not verify the expected bot identity.')
    return False


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    for logger in ('httpx', 'httpcore', 'telegram'):
        logging.getLogger(logger).setLevel(logging.CRITICAL)
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not re.fullmatch(r'[0-9]{6,20}:[A-Za-z0-9_-]{20,80}', token):
        LOG.error('Set TELEGRAM_BOT_TOKEN as a runtime secret.')
        return 1
    if sys.argv[1:] == ['--verify']:
        return 0 if verify_identity(token) else 1
    try:
        app = (Application.builder().token(token).concurrent_updates(10).post_init(init)
               .post_shutdown(shutdown).build())
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler(['start', 'help', 'ar', 'en'], commands, filters=private))
        app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, search_message))
        app.add_handler(CallbackQueryHandler(callbacks, pattern=r'^[pv]:[0-9a-f]{12}:[0-9]{1,2}$'))
        app.add_error_handler(error)
        app.run_polling(allowed_updates=['message', 'callback_query'], bootstrap_retries=2)
    except Exception as exc:
        LOG.error('Bot stopped: %s. Check the runtime secret, bot username, storage and network.', type(exc).__name__)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
