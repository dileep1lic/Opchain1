import asyncio
import logging
import time as t_time
import aiohttp
import os
import sys
from datetime import datetime, time as dt_time
from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone
import threading
import json
import upstox_client
from mystock.credentials import access_token
from asgiref.sync import sync_to_async, async_to_sync
from django.core.cache import caches
from .async_live import (
    save_sr_async_wrapper,
    calculate_data_async_optimized,
    save_live_sr_async,
    save_temp_async_wrapper,
    update_instrument_store_bulk,
    get_instrument_from_db,
    run_live_paper_trading
)
from .symbol import symbols as all_symbols
from mystock.models import OptionChain, SyncControl, SupportResistance, InstrumentStore, TempOptionChain, LiveSRData, market_view
from .market_view_service import (
    async_process_and_save_market_view
)
from datetime import timedelta
from django.db import close_old_connections
from mystock.trade_logic import get_master_levels
from channels.layers import get_channel_layer

# ── Fixed Index Symbols (अलग-अलग loops में चलेंगे) ──
FIXED_SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]

# --- SMART CACHE LOGIC START ---
def set_smart_cache(key, value, timeout, sync_db=False):
    """
    यह फंक्शन डेटा को मुख्य रूप से Redis में सेव करेगा।
    डेटाबेस (db_cache) में केवल तभी सेव करेगा जब Redis फेल हो जाए,
    या sync_db=True पास किया गया हो (ताकि DB पर हर 2 सेकंड में भारी लोड ना पड़े)।
    """
    redis_success = False
    try:
        default_cache = caches['default']
        res = default_cache.set(key, value, timeout)
        # django_redis returns True on success and None when IGNORE_EXCEPTIONS=True swallows ConnectionInterrupted
        if 'Redis' in type(default_cache).__name__:
            redis_success = bool(res)
        else:
            redis_success = (res is not False)
    except Exception as e:
        logging.warning(f"Redis Cache Set Error for key '{key}': {e}")
        print(f"Redis Cache Set Error for key '{key}': {e}")

    # अगर Redis फेल हो गया, या sync_db एक्सप्लिसिटली मांगा गया हो, तभी DB Cache में लिखें
    if not redis_success or sync_db:
        try:
            caches['db_cache'].set(key, value, timeout)
        except Exception as e:
            logging.warning(f"Database Cache Set Error for key '{key}': {e}")
            print(f"Database Cache Set Error for key '{key}': {e}")

# async wrapper बना लें ताकि लूप ब्लॉक ना हो
set_cache_async = sync_to_async(set_smart_cache)
# --- SMART CACHE LOGIC END ---
# यह फंक्शन पहले Redis से डेटा लाने की कोशिश करेगा, अगर वहाँ डेटा नहीं मिलेगा या Redis डाउन होगा, तो Database Cache से डेटा लाएगा।
def get_smart_cache(key):
    """Redis से डेटा लाएगा, फेल होने पर Database से लाएगा"""
    try:
        val = caches['default'].get(key)
        if val is not None:
            return val
    except Exception as e:
        logging.warning(f"Redis Cache Get Error for key '{key}': {e}")
        print(f"Redis Cache Get Error for key '{key}': {e}")

    try:
        return caches['db_cache'].get(key)
    except Exception as e:
        logging.warning(f"DB Cache Get Error for key '{key}': {e}")
        print(f"🔴 DB CACHE ERROR: {e}", flush=True)
        return None

# Async लूप में चलाने के लिए रैपर
get_cache_async = sync_to_async(get_smart_cache)
# --------GET SMART CACHE LOGIC END --------
# Logging setup (configured explicitly when command runs so imports stay clean)
logger = logging.getLogger(__name__)
_logging_configured = False

def _setup_logging():
    global _logging_configured
    if _logging_configured:
        return
    log_dir = os.path.join(settings.BASE_DIR, 'logs')
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)
    log_file_path = os.path.join(log_dir, "stock_sync.log")

    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        handlers=[logging.FileHandler(log_file_path, encoding='utf-8'), logging.StreamHandler(sys.stdout)]
    )
    _logging_configured = True

# ── Deduplicated Logger Helper (लगातार एक ही मैसेज को बार-बार प्रिंट होने से रोकता है) ──
_last_logged_messages = {}

def log_once(key, message, reset=False, use_logger=False):
    """
    केवल तभी लॉग/प्रिंट करें जब उस 'key' के लिए मैसेज बदला हो।
    अगर वही मैसेज बार-बार आए तो उसे दोबारा लॉग/प्रिंट न करें।
    reset=True देने पर उस key की मेमोरी साफ़ हो जाती है।
    """
    if reset:
        _last_logged_messages.pop(key, None)
        return

    if _last_logged_messages.get(key) != message:
        _last_logged_messages[key] = message
        if use_logger:
            logger.info(message)
        else:
            print(message)

def print_once(key, message, reset=False):
    log_once(key, message, reset=reset, use_logger=False)



# ── Upstox Live WebSocket Ticker (Zero Latency Tick-by-Tick) ──
_upstox_streamer_thread_started = False
_ws_last_tick_at = {}

def start_upstox_ws_streamer_thread(symbol_keys_map, main_event_loop=None):
    """
    Upstox MarketDataStreamerV3 को बैकग्राउंड थ्रेड में चलाता है
    और हर टिक पर live_options_group को टिक-बाय-टिक ब्रॉडकास्ट करता है।
    """
    global _upstox_streamer_thread_started
    if _upstox_streamer_thread_started:
        return
    _upstox_streamer_thread_started = True

    def streamer_worker():
        while True:
            streamer = None
            try:
                configuration = upstox_client.Configuration()
                token_to_use = access_token
                try:
                    from mystock.credentials import TOKEN_PATH
                    if os.path.exists(TOKEN_PATH):
                        with open(TOKEN_PATH, "r") as f:
                            fresh_token = f.read().strip()
                            if fresh_token:
                                token_to_use = fresh_token
                except Exception:
                    pass
                configuration.access_token = token_to_use

                # Reverse mapping: instrument_key -> symbol
                key_to_symbol = {}
                for s, k in symbol_keys_map.items():
                    if k:
                        key_to_symbol[k] = s

                # Default fallback mappings for major indices
                key_to_symbol.setdefault("NSE_INDEX|Nifty 50", "NIFTY")
                key_to_symbol.setdefault("NSE_INDEX|Nifty Bank", "BANKNIFTY")
                key_to_symbol.setdefault("NSE_INDEX|Nifty Fin Service", "FINNIFTY")
                key_to_symbol.setdefault("NSE_INDEX|NIFTY MID SELECT", "MIDCPNIFTY")

                keys_to_subscribe = list(key_to_symbol.keys())
                logger.info(f"🟢 [Upstox WS Streamer] Subscribing {len(keys_to_subscribe)} keys: {keys_to_subscribe}")

                streamer = upstox_client.MarketDataStreamerV3(
                    upstox_client.ApiClient(configuration),
                    keys_to_subscribe,
                    "full"
                )
                streamer.auto_reconnect(True, interval=2, retry_count=1000)

                channel_layer = get_channel_layer()
                ist = timezone.get_current_timezone()
                reconnect_needed = threading.Event()
                connected_once = threading.Event()

                def _log_future_err(fut):
                    try:
                        fut.result()
                    except Exception as group_err:
                        logger.debug(f"[Upstox WS] group_send error: {group_err}")

                def on_message(message):
                    try:
                        if isinstance(message, str):
                            data = json.loads(message)
                        else:
                            data = message

                        if data.get("type") == "market_info":
                            return

                        feeds = data.get("feeds", {})
                        if not feeds:
                            return

                        now_iso = timezone.localtime(timezone.now()).isoformat()
                        mono_now = t_time.monotonic()

                        for inst_key, feed in feeds.items():
                            ltp = None
                            ltt = None
                            cp = None

                            if "ltpc" in feed:
                                l_data = feed["ltpc"]
                                ltp = l_data.get("ltp")
                                ltt = l_data.get("ltt")
                                cp = l_data.get("cp")
                            elif "fullFeed" in feed:
                                ff = feed["fullFeed"]
                                l_data = (ff.get("indexFF", {}).get("ltpc") or 
                                          ff.get("marketFF", {}).get("ltpc") or {})
                                ltp = l_data.get("ltp")
                                ltt = l_data.get("ltt")
                                cp = l_data.get("cp")
                            elif "firstLevelWithGreeks" in feed:
                                l_data = feed["firstLevelWithGreeks"].get("ltpc") or {}
                                ltp = l_data.get("ltp")
                                ltt = l_data.get("ltt")
                                cp = l_data.get("cp")

                            if ltp is not None:
                                sym = key_to_symbol.get(inst_key)
                                if not sym:
                                    continue

                                _ws_last_tick_at[sym] = mono_now
                                tick_time = now_iso
                                if ltt:
                                    try:
                                        tick_time = datetime.fromtimestamp(int(ltt) / 1000.0, tz=ist).isoformat()
                                    except Exception:
                                        pass

                                # 1. Cache spot price for fast access
                                try:
                                    caches['default'].set(f'live_nifty_spot_{sym}', float(ltp), 43200)
                                except Exception:
                                    pass

                                # 2. Broadcast tick to live_options_group
                                if channel_layer:
                                    payload = {
                                        "type": "send_data_update",
                                        "symbol": sym,
                                        "spot_price": float(ltp),
                                        "data_time": tick_time,
                                        "close_price": float(cp) if cp is not None else None,
                                        "message": "TICK",
                                    }
                                    try:
                                        if main_event_loop is not None and main_event_loop.is_running():
                                            fut = asyncio.run_coroutine_threadsafe(
                                                channel_layer.group_send("live_options_group", payload),
                                                main_event_loop,
                                            )
                                            fut.add_done_callback(_log_future_err)
                                        else:
                                            async_to_sync(channel_layer.group_send)("live_options_group", payload)
                                    except Exception as group_err:
                                        logger.debug(f"[Upstox WS] group_send error: {group_err}")
                    except Exception as msg_err:
                        logger.debug(f"[Upstox WS] Message error: {msg_err}")

                def on_open(*args):
                    connected_once.set()
                    logger.info("🟢 [Upstox WS Streamer] Connection opened.")

                def on_error(*args):
                    err = args[0] if args else "Unknown"
                    if str(err) != "0":
                        logger.warning(f"⚠️ [Upstox WS Streamer] Error: {err}")
                    if "401 Unauthorized" in str(err):
                        logger.warning("🔑 [Upstox WS Streamer] 401 Unauthorized — triggering fresh token reconnect.")
                        reconnect_needed.set()

                def on_close(*args):
                    logger.warning(f"⚠️ [Upstox WS Streamer] Connection closed: {args}")
                    close_code = args[0] if args else None
                    if close_code == 1000 or getattr(streamer, "disconnect_valid", False):
                        reconnect_needed.set()

                def on_auto_reconnect_stopped(*args):
                    logger.warning(f"⚠️ [Upstox WS Streamer] Auto-reconnect stopped: {args}")
                    reconnect_needed.set()

                streamer.on("open", on_open)
                streamer.on("message", on_message)
                streamer.on("error", on_error)
                streamer.on("close", on_close)
                streamer.on("autoReconnectStopped", on_auto_reconnect_stopped)
                streamer.connect()

                # Watchdog loop: wait until reconnect_needed or permanent disconnect
                connect_started_at = t_time.monotonic()
                while not reconnect_needed.wait(timeout=10):
                    if getattr(streamer, "disconnect_valid", False):
                        break
                    # Give initial handshake 30s before checking dead socket
                    if not connected_once.is_set() and (t_time.monotonic() - connect_started_at) < 30:
                        continue
                    feeder = getattr(streamer, "feeder", None)
                    ws_app = getattr(feeder, "ws", None)
                    sock = getattr(ws_app, "sock", None)
                    if not getattr(streamer, "reconnect_in_progress", False) and (sock is None or not getattr(sock, "connected", False)):
                        logger.warning("⚠️ [Upstox WS Streamer] Socket inactive; recreating streamer.")
                        break

                try:
                    streamer.disconnect()
                except Exception:
                    pass
                t_time.sleep(5)
            except Exception as stream_err:
                logger.error(f"❌ [Upstox WS Streamer] Exception: {stream_err}. Retrying in 5s...")
                if streamer is not None:
                    try:
                        streamer.disconnect()
                    except Exception:
                        pass
                t_time.sleep(5)

    ws_thread = threading.Thread(target=streamer_worker, daemon=True, name="UpstoxWSStreamerThread")
    ws_thread.start()
    logger.info("🚀 [Upstox WS Streamer] Background Thread started successfully.")
    return ws_thread

bulk_create_async = sync_to_async(OptionChain.objects.bulk_create)
get_control_async = sync_to_async(SyncControl.objects.get_or_create)

class Command(BaseCommand):
    help = 'High-Speed Async Engine with Smart Expiry — Multi-Symbol'

    # Market / Trading hours (IST Timezone Aware)
    @staticmethod
    def _now_ist():
        return timezone.localtime(timezone.now())

    def is_market_hours(self):
        now = self._now_ist()
        return now.weekday() < 5 and dt_time(9, 0, 0) <= now.time() <= dt_time(15, 30, 0)

    def is_trading_hours(self):
        now = self._now_ist()
        return now.weekday() < 5 and dt_time(9, 15, 0) <= now.time() <= dt_time(15, 30, 5)

    def is_trad_hours(self):
        now = self._now_ist()
        return now.weekday() < 5 and dt_time(9, 20, 0) <= now.time() <= dt_time(15, 30, 0)

    # SyncControl name mapping: symbol → DB loop name
    LOOP_NAMES = {
        "NIFTY":       "nifty_loop",
        "BANKNIFTY":   "banknifty_loop",
        "FINNIFTY":    "finnifty_loop",
        "MIDCPNIFTY":  "midcpnifty_loop",
    }

    async def smart_sleep(self, target_seconds: float, loop_key: str = "default"):
        if target_seconds <= 0:
            return

        now_ist = self._now_ist()
        today_str = str(now_ist.date())
        target_900 = now_ist.replace(hour=9, minute=0, second=0, microsecond=0)
        target_915 = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
        market_close_1535 = now_ist.replace(hour=15, minute=35, second=0, microsecond=0)

        # 1. 09:00:00 से पहले: आज के लिए एक बार रन हो जाए, फिर सीधे 09:00:00 तक शेड्यूल
        if now_ist < target_900:
            pre900_attr = f"_pre900_ran_{loop_key}"
            if getattr(self, pre900_attr, None) != today_str:
                setattr(self, pre900_attr, today_str)
            rem_900 = (target_900 - self._now_ist()).total_seconds()
            if rem_900 > 0:
                print_once(
                    f"{loop_key}_fetcher_hours",
                    f"⏰ [{loop_key}] Pre-09:00 single run done. Scheduled until 09:00:00 ({rem_900:.0f}s)."
                )
                await asyncio.sleep(rem_900)
            return

        # 2. 15:35:00 के बाद: अगले दिन सुबह 09:00:00 तक सो जाएं (बेवजह लूप बंद/सुप्त)
        if now_ist >= market_close_1535:
            next_900 = (now_ist + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
            rem_next_900 = max(0.0, (next_900 - self._now_ist()).total_seconds())
            if rem_next_900 > 0:
                print_once(
                    f"{loop_key}_fetcher_hours",
                    f"🌙 [{loop_key}] Market closed after 15:35. Sleeping until next 09:00:00 ({rem_next_900:.0f}s)."
                )
                await asyncio.sleep(rem_next_900)
            return

        # 3. यदि यह स्लीप 09:15:00 को पार कर रहा है, तो ठीक 09:15:00 पर रोक दें
        wake_at = now_ist.timestamp() + target_seconds
        if now_ist < target_915 and wake_at > target_915.timestamp():
            sleep_sec = max(0.0, (target_915 - now_ist).total_seconds())
        else:
            sleep_sec = target_seconds

        if sleep_sec > 0:
            await asyncio.sleep(sleep_sec)

    async def get_active_symbol_expiry(self, symbol, today_str=None):
        """
        Symbol के लिए इंस्ट्रूमेंट की key और आज या आज के बाद की सबसे निकटतम वैध एक्सपायरी प्राप्त करें।
        अगर कोई एक्सपायरी आज या आज के बाद नहीं है, तो None रिटर्न करेगा।
        """
        if today_str is None:
            today_str = str(self._now_ist().date())

        key, lot, expiries = await get_instrument_from_db(symbol)
        if not key or not expiries:
            return None, None

        # सिर्फ आज या आज के बाद की वैध एक्सपायरी चुनें
        valid_expiries = [str(exp) for exp in expiries if str(exp) >= today_str]
        active_expiry = valid_expiries[0] if valid_expiries else None
        return key, active_expiry

    @staticmethod
    def _is_store_fresh_today(last_entry, today_ist):
        if not last_entry or not last_entry.last_updated:
            return False
        return timezone.localtime(last_entry.last_updated).date() == today_ist

    async def ensure_instrument_store_fresh(self, today_ist, force=False):
        """
        Thread/coroutine-safe InstrumentStore refresh using IST date comparison.
        Returns True if update_instrument_store_bulk() ran, False otherwise.
        """
        if not hasattr(self, "_instrument_refresh_lock") or self._instrument_refresh_lock is None:
            self._instrument_refresh_lock = asyncio.Lock()

        async with self._instrument_refresh_lock:
            if not force:
                store_count = await sync_to_async(InstrumentStore.objects.count)()
                if store_count > 0:
                    last_entry = await sync_to_async(InstrumentStore.objects.order_by('-last_updated').first)()
                    if self._is_store_fresh_today(last_entry, today_ist):
                        return False

            logger.info("🔄 Refreshing Instrument Database (Stale, Missing, or Forced)...")
            await sync_to_async(update_instrument_store_bulk)()
            return True

    def handle(self, *args, **options):
        _setup_logging()
        logger.info('🚀 Starting High-Speed Async Engine...') 
        try:
            asyncio.run(self.main_loop())
        except KeyboardInterrupt:
            logger.warning('Stopped by user.')

    async def main_loop(self):
        """Startup: Instrument DB refresh, expiry fetch, सभी loops launch करो"""
        self._instrument_refresh_lock = asyncio.Lock()

        # --- 1. SMART UPDATE CHECK (IST Timezone-aware) ---
        today = self._now_ist().date()
        today_str = str(today)

        refreshed = await self.ensure_instrument_store_fresh(today)
        if not refreshed:
            # चेक करें कि क्या NIFTY की एक्सपायरी अभी भी वैध है (आज या आज के बाद)
            _, n_exp = await self.get_active_symbol_expiry("NIFTY", today_str)
            if not n_exp:
                refreshed = await self.ensure_instrument_store_fresh(today, force=True)

        # --- 2. हर Fixed Symbol की Expiry DB से fetch करो ---
        logger.info('⏳ Fetching expiries from InstrumentStore...')
        symbol_expiries = {}   # {"NIFTY": "2025-01-30", "BANKNIFTY": ...}
        symbol_keys = {}       # {"NIFTY": "NSE_INDEX|Nifty 50", ...}
        for sym in FIXED_SYMBOLS:
            key, active_exp = await self.get_active_symbol_expiry(sym, today_str)
            if (not key or not active_exp) and not refreshed and sym in all_symbols:
                # यदि symbol.py में होने के बावजूद एक्सपायरी नहीं मिली, तो एक बार ही DB अपडेट करें
                refreshed = await self.ensure_instrument_store_fresh(today, force=True)
                key, active_exp = await self.get_active_symbol_expiry(sym, today_str)

            if not key or not active_exp:
                logger.error(f"❌ {sym} valid expiry missing in InstrumentStore. Skipping.")
                continue

            symbol_expiries[sym] = active_exp
            symbol_keys[sym] = key
            logger.info(f"✅ {sym} Active Expiry: {active_exp} | Key: {key}")

        if not symbol_expiries:
            logger.error("❌ कोई भी Fixed Symbol का expiry नहीं मिला। Engine बंद।")
            return

        # --- 3. Others (stocks) Expiry ---
        other_symbols = [s for s in all_symbols if s not in FIXED_SYMBOLS]
        common_expiry = None
        for stk in other_symbols:
            s_key, s_exp = await self.get_active_symbol_expiry(stk, today_str)
            if s_exp:
                common_expiry = s_exp
                logger.info(f"✅ Stocks Expiry ({stk}): {common_expiry}")
                break

        if not common_expiry:
            logger.warning("⚠️ Stock Expiry not found. Others loop won't start.")

        # --- 3.5 Upstox Live WebSocket Streamer Start (Tick-by-Tick) ---
        start_upstox_ws_streamer_thread(symbol_keys, main_event_loop=asyncio.get_running_loop())

        # --- 4. सभी Loops एक साथ Start करो ---
        async with aiohttp.ClientSession() as session:
            loops = []
            for sym in FIXED_SYMBOLS:
                if sym in symbol_expiries:
                    queue = asyncio.Queue(maxsize=2)
                    u_key = symbol_keys.get(sym, "")
                    loops.append(self.data_fetcher_loop(session, symbol_expiries[sym], sym, queue, u_key))
                    loops.append(self.data_processor_loop(sym, queue))
            if common_expiry and other_symbols:
                loops.append(self.others_sr_loop(session, other_symbols, common_expiry))

            logger.info(f"🚀 Starting {len(loops)} async loops: {list(symbol_expiries.keys()) + (['others'] if common_expiry else [])}")
            await asyncio.gather(*loops)


    async def data_fetcher_loop(self, session, expiry, fixes_sym, queue, underlying_key=""):
        """Index Symbol Loop — Fetcher (NIFTY / BANKNIFTY / FINNIFTY / MIDCPNIFTY)"""
        current_expiry = expiry
        current_underlying_key = underlying_key
        last_checked_date = self._now_ist().date()

        while True:
            # 🔄 24/7 Expiry Rollover Check (IST Date + Lock Protected + Exception Safe)
            today_date = self._now_ist().date()
            today_str = str(today_date)

            if today_date != last_checked_date or today_str > str(current_expiry):
                try:
                    logger.info(f"🔄 Date changed or expiry lapsed for [{fixes_sym}]. Rolling over expiry...")
                    await self.ensure_instrument_store_fresh(today_date)

                    new_key, new_exp = await self.get_active_symbol_expiry(fixes_sym, today_str)
                    if new_exp:
                        current_expiry = new_exp
                        if new_key:
                            current_underlying_key = new_key
                        logger.info(f"✅ [{fixes_sym}] Successfully rolled over to new expiry: {current_expiry}")
                    else:
                        logger.warning(f"⚠️ [{fixes_sym}] Could not find new active expiry for date {today_str}.")
                    last_checked_date = today_date
                except Exception as rollover_err:
                    logger.error(f"⚠️ [{fixes_sym}] Rollover check error (will retry): {rollover_err}")

            # 1. DB Control Check — हर symbol का अपना control name
            loop_ctrl_name = self.LOOP_NAMES.get(fixes_sym, "nifty_loop")
            try:
                ctrl, _ = await get_control_async(name=loop_ctrl_name)
            except Exception as e:
                logger.error(f"DB Connection Error [{fixes_sym}], retrying in 10s: {e}")
                await asyncio.sleep(10)
                continue
    
            if not ctrl.is_active:
                # print(f"⏸️  { fixes_sym} Loop Paused.") 
                await asyncio.sleep(10)
                continue

            try:
                df = await calculate_data_async_optimized(session, fixes_sym, current_expiry)
                if df is not None and not df.empty:
                    print_once(f"{fixes_sym}_no_data", None, reset=True)
                    # 🟢 Spot Price लें
                    spot_price = float(df['Spot_Price'].iloc[0])
                    # यदि Queue फुल है, तो पुराना आइटम हटाकर फ्रेश डेटा डालें
                    if queue.full():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    await queue.put({
                        'symbol': fixes_sym,
                        'df': df,
                        'spot_price': spot_price,
                        'expiry': current_expiry,
                        'underlying_key': current_underlying_key
                    })
                else:
                    print_once(f"{fixes_sym}_no_data", f"⚠️ [{fixes_sym}] No data returned for expiry {current_expiry}.")

            except Exception as e:
                logger.error(f"[{fixes_sym}] Fetcher Loop Error: {e}")
            
            # ट्रेडिंग आवर्स में 2s, मार्केट आवर्स में 15s, बाकी 60s
            if self.is_trading_hours():
                print_once(f"{fixes_sym}_fetcher_hours", None, reset=True)
                await self.smart_sleep(2)
            elif self.is_market_hours():
                print_once(f"{fixes_sym}_fetcher_hours", None, reset=True)
                await self.smart_sleep(15)
            else:
                if self._now_ist().time() >= dt_time(9, 0, 0):
                    print_once(
                        f"{fixes_sym}_fetcher_hours",
                        f"⏸️  [{fixes_sym}] Fetcher Loop Outside Market Hours. Sleeping for 60s."
                    )
                await self.smart_sleep(60, loop_key=fixes_sym)

    async def data_processor_loop(self, fixes_sym, queue):
        """Index Symbol Loop — Processor"""
        last_db_save_time = 0
        last_seen_spot_price = None
        has_new_data_to_save = True
        last_connection_close_time = t_time.time()
        last_history_date = None
        last_history_expiry = None

        while True:
            item = await queue.get()
            try:
                df = item['df']
                spot_price = item['spot_price']
                expiry = item.get('expiry') or (str(df['expiry'].iloc[0]) if 'expiry' in df.columns and not df.empty else None)
                underlying_key = item.get('underlying_key', '')
                now_ist = self._now_ist()
                today_ist = now_ist.date()
                now_ist_iso = now_ist.isoformat()
                is_trading = self.is_trading_hours()
                
                # close_old_connections 60 सेकंड के टाइमर पर
                current_time_conn = t_time.time()
                if current_time_conn - last_connection_close_time > 60:
                    await sync_to_async(close_old_connections)()
                    last_connection_close_time = current_time_conn

                # 🟢 पूरे डेटा का Totals कैलकुलेट करें
                nifty_totals = {
                    'total_ce_oi': float(df['CE_OI'].sum() or 0),
                    'total_pe_oi': float(df['PE_OI'].sum() or 0),
                    'total_ce_coi': float(df['CE_COI'].sum() or 0),
                    'total_pe_coi': float(df['PE_COI'].sum() or 0),
                }
                # इसे 12 घंटे (43200 सेकंड) के लिए कैश करें
                await set_cache_async(f'live_nifty_totals_{fixes_sym}', nifty_totals, 43200)
                
                # 1. DataFrame को Strike_Price के क्रम में Sort करें
                df = df.sort_values(by='Strike_Price').reset_index(drop=True)

                # 3. ATM Strike का Index पता करें
                atm_index = (df['Strike_Price'] - spot_price).abs().idxmin()

                # 4. 30 छोटी और 30 बड़ी स्ट्राइक की रेंज निकालें
                start_index = max(0, atm_index - 30)
                end_index = min(len(df), atm_index + 31)

                # 5. DataFrame को फ़िल्टर करें
                filtered_df = df.iloc[start_index:end_index]

                # 🟢 DataFrame को Dictionary में बदलकर Cache में डालें
                live_data_dict = filtered_df.to_dict('records')
                await set_cache_async(f'live_nifty_data_{fixes_sym}', live_data_dict, 43200)

                # WS tick हाल ही में आया हो तो REST वाले पुराने spot_price से उसे overwrite न करें
                ws_recent = (t_time.monotonic() - _ws_last_tick_at.get(fixes_sym, 0)) < 5
                if not ws_recent:
                    await set_cache_async(f'live_nifty_spot_{fixes_sym}', spot_price, 43200)

                # 🚀 === 0. Market View Service: Calculate & Save to market_view table (Only in Trading Hours) === 🚀
                try:
                    mv_payload = await async_process_and_save_market_view(
                        symbol=fixes_sym,
                        underlying_key=underlying_key,
                        expiry_date=expiry,
                        oc_data=df,
                        spot=spot_price,
                        save_db=is_trading
                    )
                    if mv_payload and is_trading:
                        mv_log_msg = (
                            f"✅ [{fixes_sym}] market_view saved to DB: "
                            f"R={mv_payload.get('resistance_strike')} S={mv_payload.get('support_strike')} "
                            f"View={mv_payload.get('final_view')}"
                        )
                        log_once(f"{fixes_sym}_market_view", mv_log_msg, use_logger=True)
                except Exception as mv_err:
                    logger.error(f"⚠️ [{fixes_sym}] market_view Error: {mv_err}")
                
                # 🟢 ट्रेडिंग ऑवर्स में हर 10 सेकंड में OptionChain DB में सेव करें
                current_time = t_time.time()

                if is_trading:
                    print_once(f"{fixes_sym}_proc_hours", None, reset=True)
                    current_spot_price = spot_price

                    # 🚀 1. हर टिक पर चेक करें कि क्या प्राइस पिछले सेकंड से बदला है?
                    if last_seen_spot_price != current_spot_price:
                        has_new_data_to_save = True  # हलचल हुई है, इसे सेव करना ज़रूरी है!
                        last_seen_spot_price = current_spot_price

                    # 👈 2. 10 सेकंड का टाइमर चेक करें
                    if current_time - last_db_save_time >= 10:
                        # अगर प्राइस बदला है या 30 सेकंड से ज्यादा हो गए हैं तो सेव करें
                        if has_new_data_to_save or (current_time - last_db_save_time >= 30):
                            entries = [OptionChain(
                                Time=row.get('Time'),
                                Symbol=row.get('Symbol'),
                                Lot_size=row.get('Lot_size'),
                                Expiry_Date=row.get('expiry') or None,
                                Strike_Price=row.get('Strike_Price'),
                                Spot_Price=row.get('Spot_Price'),
                                # CE Data
                                CE_Delta=row.get('CE_Delta'),
                                CE_RANGE=row.get('CE_RANGE'),
                                CE_IV=row.get('CE_IV'),
                                CE_COI_percent=row.get('CE_COI_percent'),
                                CE_COI=row.get('CE_COI'),
                                CE_OI_percent=row.get('CE_OI_percent'),
                                CE_OI=row.get('CE_OI'),
                                CE_Volume_percent=row.get('CE_Volume_percent'),
                                CE_Volume=row.get('CE_Volume'),
                                CE_CLTP=row.get('CE_CLTP'),
                                CE_LTP=row.get('CE_LTP'),
                                Reversl_Ce=row.get('Reversl_Ce'),

                                # PE Data
                                Reversl_Pe=row.get('Reversl_Pe'),
                                PE_LTP=row.get('PE_LTP'),
                                PE_CLTP=row.get('PE_CLTP'),
                                PE_Volume=row.get('PE_Volume'),
                                PE_Volume_percent=row.get('PE_Volume_percent'),
                                PE_OI=row.get('PE_OI'),
                                PE_OI_percent=row.get('PE_OI_percent'),
                                PE_COI=row.get('PE_COI'),
                                PE_COI_percent=row.get('PE_COI_percent'),
                                PE_IV=row.get('PE_IV'),
                                PE_RANGE=row.get('PE_RANGE'),
                                PE_Delta=row.get('PE_Delta'),
                            ) for row in live_data_dict]

                            # 🚀 सुरक्षा कवच (Try-Except Block)
                            try:
                                await bulk_create_async(entries)
                                # ✅ FIX: सेव सक्सेसफुल होने पर फ्लैग को वापस False करना ज़रूरी है!
                                has_new_data_to_save = False 
                            except Exception as db_error:
                                logger.error(f"⚠️ DB Save Error (Ignored): {db_error}")
                                print(f"⚠️ DB Save Error (Ignored): {db_error}")

                            last_db_save_time = current_time
                        
                else:
                    print_once(f"{fixes_sym}_proc_hours", f"⏸️  [{fixes_sym}] Processor Outside Trading Hours.")

                master_levels = None
                try:
                    history_key = f"moving_history_all_{fixes_sym.upper()}"
                    full_df_records = df.to_dict('records') if is_trading else []

                    if is_trading:
                        # दिन या एक्सपायरी बदलने पर पुरानी हिस्ट्री साफ़ करें
                        if last_history_date != today_ist or last_history_expiry != expiry:
                            history_data = {}
                            last_history_date = today_ist
                            last_history_expiry = expiry
                        else:
                            history_data = await get_cache_async(history_key) or {}

                        for row in full_df_records:
                            s = float(row['Strike_Price'])
                            if s not in history_data:
                                history_data[s] = {'ce_hist': [], 'pe_hist': []}

                            ce_val = row.get('Reversl_Ce')
                            if ce_val is not None and float(ce_val) > 0:
                                history_data[s]['ce_hist'].append({"time": now_ist_iso, "value": float(ce_val)})
                                history_data[s]['ce_hist'] = history_data[s]['ce_hist'][-5:]

                            pe_val = row.get('Reversl_Pe')
                            if pe_val is not None and float(pe_val) > 0:
                                history_data[s]['pe_hist'].append({"time": now_ist_iso, "value": float(pe_val)})
                                history_data[s]['pe_hist'] = history_data[s]['pe_hist'][-5:]

                        # ✅ SAVE CACHE HERE SO get_master_levels SEES IT
                        await set_cache_async(history_key, history_data, 43200)

                    # ✅ FIX Bug 4: master_levels एक बार निकालो
                    master_levels = await sync_to_async(get_master_levels)(fixes_sym)
                    eff_res = float(master_levels["R"]["strike"] or 0)
                    eff_sup = float(master_levels["S"]["strike"] or 0)

                    # 🔴 LIVE: Strike info WebSocket में भेजो (frontend इसी से detect करेगा)
                    try:
                        channel_layer = get_channel_layer()
                        if channel_layer:
                            await channel_layer.group_send(
                                "live_options_group",
                                {
                                    "type": "send_data_update",
                                    "symbol": fixes_sym,
                                    "spot_price": spot_price,
                                    "data_time": now_ist_iso,
                                    "message": "SR_UPDATE",
                                    "r_strike": eff_res,   # 🔴 R Strike
                                    "s_strike": eff_sup,   # 🔴 S Strike
                                    "r_entry": master_levels["R"].get("entry"),
                                    "s_entry": master_levels["S"].get("entry"),
                                    "r_status": master_levels["R"].get("status"),
                                    "s_status": master_levels["S"].get("status"),
                                    "scenario_no": master_levels.get("scenario_no"),
                                    "final_view": master_levels.get("final_view"),
                                }
                            )
                    except Exception:
                        pass  # WebSocket error से main loop ना टूटे

                    if is_trading:
                        # ✅ FIX Bug 3: Strike price नहीं — Reversal VALUE save करो
                        if "master_res" not in history_data: history_data["master_res"] = []
                        if "master_sup" not in history_data: history_data["master_sup"] = []

                        res_val = None
                        sup_val = None

                        for row in full_df_records:
                            if float(row['Strike_Price']) == eff_res and row.get('Reversl_Ce') and float(row['Reversl_Ce']) > 0:
                                res_val = float(row['Reversl_Ce'])
                            if float(row['Strike_Price']) == eff_sup and row.get('Reversl_Pe') and float(row['Reversl_Pe']) > 0:
                                sup_val = float(row['Reversl_Pe'])

                        if res_val is not None:
                            history_data["master_res"].append({"time": now_ist_iso, "value": res_val})
                            history_data["master_res"] = history_data["master_res"][-5:]

                        if sup_val is not None:
                            history_data["master_sup"].append({"time": now_ist_iso, "value": sup_val})
                            history_data["master_sup"] = history_data["master_sup"][-5:]

                        await set_cache_async(history_key, history_data, 43200)

                except Exception as e:
                    print(f"❌ History Update Error: {e}")

                # 🤖 Bot trading trigger 
                bot_loop_name = f"{fixes_sym.lower()}_bot"  # nifty_bot, banknifty_bot, finnifty_bot, midcpnifty_bot
                bot_ctrl, _ = await get_control_async(name=bot_loop_name)
                if bot_ctrl.is_active:
                    if self.is_trad_hours():  # Bot trading hours check
                        print_once(f"{fixes_sym}_bot_status", None, reset=True)
                        if master_levels is not None:
                            print_once(f"{fixes_sym}_master_levels", None, reset=True)
                            await sync_to_async(run_live_paper_trading)(
                                df=df,
                                symbol=fixes_sym,
                                master_levels=master_levels, 
                            )
                        else:
                            print_once(f"{fixes_sym}_master_levels", f"⚠️ [{fixes_sym}] Master levels नहीं मिला, Bot Trading स्किप की गई।")
                    else:
                        print_once(f"{fixes_sym}_bot_status", f"⏸️ [{fixes_sym}] Bot Loop Outside Side Trading Hours., Stop trades.")
                else:
                    print_once(f"{fixes_sym}_bot_status", f"🤖 [{fixes_sym}] Bot Loop is Paused. Data saving, no trades.")
                    
            except Exception as e:
                logger.error(f"[{fixes_sym}] Processor Loop Error: {e}")
            finally:
                queue.task_done()
            
    async def others_sr_loop(self, session, symbols, expiry):
        """Batched Loop for non-fixed symbols with dynamic expiry rollover"""
        current_expiry = expiry
        last_checked_date = self._now_ist().date()
        last_connection_close_time = t_time.time()

        async def process_one(sym):
            try:
                df = await calculate_data_async_optimized(session, sym, current_expiry)
                if df is not None and not df.empty:
                    # 1. Save Support Resistance (Existing)
                    await save_sr_async_wrapper(df, sym)

                    # 2. Save FULL DATA to TempOptionChain (New)
                    await save_temp_async_wrapper(df, sym)

                    await save_live_sr_async(df, sym)
                    return True
            except Exception as e:
                logger.error(f"Error {sym}: {e}")
            return False

        while True:
            # 🔄 24/7 Expiry Rollover Check for Stocks
            today_date = self._now_ist().date()
            today_str = str(today_date)

            if today_date != last_checked_date or today_str > str(current_expiry):
                try:
                    await self.ensure_instrument_store_fresh(today_date)
                    for stk in symbols:
                        _, new_exp = await self.get_active_symbol_expiry(stk, today_str)
                        if new_exp:
                            current_expiry = new_exp
                            logger.info(f"✅ [Others Loop] Rolled over stocks expiry to: {current_expiry}")
                            break
                    last_checked_date = today_date
                except Exception as rollover_err:
                    logger.error(f"⚠️ [Others Loop] Rollover check error (will retry): {rollover_err}")

            current_time_conn = t_time.time()
            if current_time_conn - last_connection_close_time > 60:
                try:
                    await sync_to_async(close_old_connections)()
                except Exception:
                    pass
                last_connection_close_time = current_time_conn

            try:
                ctrl, _ = await get_control_async(name="others_loop")
            except Exception as e:
                logger.error(f"DB Connection Error [others_loop], retrying in 10s: {e}")
                await asyncio.sleep(10)
                continue

            if not ctrl.is_active:
                await asyncio.sleep(10)
                continue
            
            if self.is_trading_hours():
                print_once("others_loop_hours", None, reset=True)
                try:
                    start_time = t_time.time()
                    logger.info("--- Batched Sync Started ---")
                    
                    total_success = 0
                    batch_size = 20
                    
                    # --- BATCHING LOGIC START ---
                    for i in range(0, len(symbols), batch_size):
                        batch_start_time = t_time.time()
                        batch = symbols[i : i + batch_size]
                        
                        tasks = [process_one(sym) for sym in batch]
                        results = await asyncio.gather(*tasks)
                        
                        total_success += sum(1 for r in results if r)
                        current_time = t_time.time()
                        batch_duration = current_time - batch_start_time
                        total_symbols_processed = i + len(batch)
                        print(
                            f"batch {i//batch_size + 1} completed | "
                            f"Batch Time: {batch_duration:.2f}s | "
                            f"Success so far: {total_success}/{total_symbols_processed} symbols"
                        )

                        if i + batch_size < len(symbols):
                            await asyncio.sleep(0)
                    # --- BATCHING LOGIC END ---
                    
                    duration = t_time.time() - start_time
                    logger.info(f"🚀 Cycle Completed: expiry:{current_expiry} | {total_success}/{len(symbols)} symbols in {duration:.2f}s")
                except Exception as e:
                    print(f"Others Loop Error: {e}") 
                await asyncio.sleep(180)
            else:
                print_once("others_loop_hours", "⏸️  Others Loop Outside Trading Hours.")
                await asyncio.sleep(60) 
            