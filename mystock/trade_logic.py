from django.test import TestCase

import re
import math
from datetime import datetime, time as dt_time
from django.utils import timezone
from django.core.cache import caches
from django.db.models import Q
from .models import OptionChain, PaperTrade, market_view, InstrumentStore, BotSettings
from .levels_logic import calculate_eff_res, calculate_eff_sup, parse_status_type, STEP_MAP, parse_sr_status


# ========================================================
# SMART CACHE OVERRIDE (FAILOVER MECHANISM)
# ========================================================
class SmartCache:
    def get(self, key, default=None):
        try:
            val = caches['default'].get(key)
            if val is not None:
                return val
        except Exception:
            pass
        try:
            val = caches['db_cache'].get(key)
            if val is not None:
                return val
        except Exception:
            pass
        return default

    def set(self, key, value, timeout=None):
        try:
            caches['default'].set(key, value, timeout)
        except Exception:
            pass
        try:
            caches['db_cache'].set(key, value, timeout)
        except Exception:
            pass

    def delete(self, key):
        try:
            caches['default'].delete(key)
        except Exception:
            pass
        try:
            caches['db_cache'].delete(key)
        except Exception:
            pass


cache = SmartCache()


BOT_SETTINGS_CACHE_KEYS = ('bot_settings_cache', 'bot_settings_v1', 'admin_status_api_v1')


def get_bot_settings():
    """Return BotSettings(id=1) from cache or DB with separate buffer fields."""
    settings = cache.get('bot_settings_cache')
    if (
        settings is None
        or not hasattr(settings, 'target_buffer')
        or not hasattr(settings, 'sl_buffer')
    ):
        settings, _ = BotSettings.objects.get_or_create(id=1)
        cache.set('bot_settings_cache', settings, 300)
    return settings


def invalidate_bot_settings_cache():
    """Clear all BotSettings-related cache entries across Redis and DB cache."""
    for key in BOT_SETTINGS_CACHE_KEYS:
        cache.delete(key)


def compute_buffered_exit_levels(
    trade_type,
    entry_spot,
    raw_target,
    raw_sl,
    target_pts,
    sl_pts,
    target_buffer,
    sl_buffer,
):
    """Compute effective (target, sl) levels using separate target_buffer and sl_buffer."""
    entry = float(entry_spot)
    tgt_pts = float(target_pts)
    stop_pts = float(sl_pts)
    tgt_buf = float(target_buffer)
    sl_buf = float(sl_buffer)

    has_target = raw_target is not None and float(raw_target) > 0
    has_sl = raw_sl is not None and float(raw_sl) > 0

    if trade_type == 'PUT':
        base_target = float(raw_target) if has_target else (entry - tgt_pts)
        base_sl = float(raw_sl) if has_sl else (entry + stop_pts)
        if base_sl <= entry:
            base_sl = entry + stop_pts
        eff_target = base_target + tgt_buf
        eff_sl = base_sl + sl_buf
    else:
        base_target = float(raw_target) if has_target else (entry + tgt_pts)
        base_sl = float(raw_sl) if has_sl else (entry - stop_pts)
        if base_sl >= entry:
            base_sl = entry - stop_pts
        eff_target = base_target - tgt_buf
        eff_sl = base_sl - sl_buf

    return round(eff_target, 2), round(eff_sl, 2)


# ==========================================
# ACTIVE TRADE OVERRIDE HELPER
# ==========================================
def get_active_trade_data(symbol, selected_date):
    open_trade = PaperTrade.objects.filter(
        symbol=symbol,
        trade_date=selected_date,
        result__in=["OPEN", "PENDING"],
    ).first()
    if open_trade and open_trade.entry_strike:
        return float(open_trade.entry_strike), open_trade.trade_type
    return None, None


def get_master_levels(symbol, selected_date=None, use_cache=False):
    if selected_date is None:
        selected_date = timezone.now().date()

    symbol_upper = re.sub(r'[^A-Z]', '', symbol.upper()) # (ex: 'NSE_INDEX|NIFTY 50' से सिर्फ 'NIFTY' निकालें)
    today = timezone.now().date()
    cache_key_live = f"master_levels_{symbol_upper}"
    cache_key_date = f"master_levels_{symbol_upper}_{selected_date}"

    # 🚀 अगर use_cache True है, तो पहले Cache से चेक करें
    if use_cache:
        cached_levels = cache.get(cache_key_live if selected_date == today else cache_key_date)
        if cached_levels:
            return cached_levels

    step = STEP_MAP.get(symbol_upper, 50)

  

    tolerance = 30.0

    levels = {
        "R": {"strike": 0, "entry": None, "target": None, "sl": None, "status": "", "tag": "R"},
        "S": {"strike": 0, "entry": None, "target": None, "sl": None, "status": "", "tag": "S"},
        "scenario_no": None,
        "final_view": None,
    }

    def get_rev_val(strike, side, period=1):
        today = timezone.now().date()

        if selected_date == today:
            history_key  = f"moving_history_all_{symbol.upper()}"
            history_data = cache.get(history_key)
            strike_float = float(strike)

            if history_data and strike_float in history_data:
                full_hist    = history_data[strike_float].get('ce_hist' if side == 'CE' else 'pe_hist', [])
                last_n_ticks = full_hist[-period:]
                if last_n_ticks:
                    total_val, valid_count = 0.0, 0
                    for tick in last_n_ticks:
                        val = float(tick.get('value', 0))
                        if val > 0:
                            total_val  += val
                            valid_count += 1
                    if valid_count > 0:
                        return round(total_val / valid_count, 2)

        start_dt = timezone.make_aware(datetime.combine(selected_date, dt_time.min)) if not timezone.is_aware(datetime.combine(selected_date, dt_time.min)) else datetime.combine(selected_date, dt_time.min)
        end_dt = timezone.make_aware(datetime.combine(selected_date, dt_time.max)) if not timezone.is_aware(datetime.combine(selected_date, dt_time.max)) else datetime.combine(selected_date, dt_time.max)
        rows = (
            OptionChain.objects
            .filter(Symbol=symbol.upper(), Time__range=(start_dt, end_dt), Strike_Price=strike)
            .order_by('-Time')[:period]
        )

        total_val, valid_count = 0.0, 0
        for row in rows:
            val = float(row.Reversl_Ce) if side == 'CE' else float(row.Reversl_Pe)
            if val and val > 0 and not math.isinf(val) and not math.isnan(val):
                total_val  += val
                valid_count += 1

        return round(total_val / valid_count, 2) if valid_count > 0 else None

    # ══════════════════════════════════════════════════════════════
    # Market View Service के Cache (केस) या Database से डेटा प्राप्त करें
    # ══════════════════════════════════════════════════════════════
    today = timezone.now().date()
    mv_data = None

    if selected_date == today:
        # 1. पहले Cache से चेक करें
        mv_data = cache.get(f"market_view_{symbol_upper}")
        if not mv_data:
            mv_data = cache.get(f"prev_market_view_entry_{symbol_upper}")
        if not mv_data:
            inst = InstrumentStore.objects.filter(symbol=symbol_upper).first()
            if inst and inst.expiry_dates:
                mv_data = cache.get(f"prev_market_view_entry_{symbol_upper}_{inst.expiry_dates[0]}")

    # 2. अगर Cache में नहीं मिला, तो market_view DB टेबल से लें
    if not mv_data:
        start_dt = timezone.make_aware(datetime.combine(selected_date, dt_time.min))
        end_dt = timezone.make_aware(datetime.combine(selected_date, dt_time.max))
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        mv_obj = (
            market_view.objects
            .filter(underlyingAsset__iexact=symbol_upper, ltt_index__range=(start_ms, end_ms))
            .order_by('-ltt_index')
            .first()
        )
        if not mv_obj and selected_date == today:
            mv_obj = market_view.objects.filter(underlyingAsset__iexact=symbol_upper).order_by('-ltt_index').first()

        # 🟢 सुरक्षित फॉलबैक: market_view टेबल से सिंबल का सबसे लेटेस्ट रिकॉर्ड लें
        if not mv_obj:
            mv_obj = market_view.objects.filter(underlyingAsset__iexact=symbol_upper).order_by('-ltt_index').first()

        # 🟢 अगर उस सिंबल का भी न मिले, तो market_view टेबल का कोई भी सबसे लेटेस्ट रिकॉर्ड लें
        if not mv_obj:
            mv_obj = market_view.objects.order_by('-ltt_index').first()

        if mv_obj:
            mv_data = {
                'safe_top_strike': mv_obj.safe_top_strike,
                'safe_bottom_strike': mv_obj.safe_bottom_strike,
                'risky_top_strike': mv_obj.risky_top_strike,
                'risky_bottom_strike': mv_obj.risky_bottom_strike,
                'safe_top_price': mv_obj.safe_top_price,
                'safe_bottom_price': mv_obj.safe_bottom_price,
                'scenario_no': mv_obj.scenario_no,
                'resistance_strike': mv_obj.resistance_strike,
                'resistance_status': mv_obj.resistance_status,
                'resistance_status_strike': mv_obj.resistance_status_strike,
                'support_strike': mv_obj.support_strike,
                'support_status': mv_obj.support_status,
                'support_status_strike': mv_obj.support_status_strike,
                'resistance_view': mv_obj.resistance_view,
                'support_view': mv_obj.support_view,
                'final_view': mv_obj.final_view,
                'resistance_shifting_status': mv_obj.resistance_shifting_status,
                'support_shifting_status': mv_obj.support_shifting_status,
                'resistance_is_shifted': getattr(mv_obj, 'resistance_is_shifted', False),
                'support_is_shifted': getattr(mv_obj, 'support_is_shifted', False),
            }

    if not mv_data:
        return levels

    # Market View Service के केस (Case / Scenario) से लेवल्स निकालें
    safe_top = float(mv_data.get('safe_top_strike') or 0)
    safe_bot = float(mv_data.get('safe_bottom_strike') or 0)
    scenario_no = mv_data.get('scenario_no', 0)

    r_status = str(mv_data.get('resistance_status') or 'STRONG')
    s_status = str(mv_data.get('support_status') or 'STRONG')
    r_base = float(mv_data.get('resistance_strike') or 0)
    s_base = float(mv_data.get('support_strike') or 0)
    r_target = float(mv_data.get('resistance_status_strike') or r_base)
    s_target = float(mv_data.get('support_status_strike') or s_base)

    is_r_shifted = bool(mv_data.get('resistance_is_shifted'))
    is_s_shifted = bool(mv_data.get('support_is_shifted'))
    if not is_r_shifted:
        r_shift_text = str(mv_data.get('resistance_shifting_status') or '')
        if "SHIFTED" in r_shift_text.upper():
            is_r_shifted = True
    if not is_s_shifted:
        s_shift_text = str(mv_data.get('support_shifting_status') or '')
        if "SHIFTED" in s_shift_text.upper():
            is_s_shifted = True

    r_type_for_calc = f"SHIFTED {r_status}" if (is_r_shifted and "SHIFTED" not in r_status.upper()) else r_status
    s_type_for_calc = f"SHIFTED {s_status}" if (is_s_shifted and "SHIFTED" not in s_status.upper()) else s_status

    eff_res = safe_top if safe_top > 0 else calculate_eff_res(r_type_for_calc, s_type_for_calc, r_base, r_target, step)
    eff_sup = safe_bot if safe_bot > 0 else calculate_eff_sup(s_type_for_calc, r_type_for_calc, s_base, s_target, step)

    r_prefix = "SHIFTED " if (is_r_shifted and "SHIFTED" not in r_status.upper()) else ""
    s_prefix = "SHIFTED " if (is_s_shifted and "SHIFTED" not in s_status.upper()) else ""

    res_status = f"{r_prefix}{r_status}"
    sup_status = f"{s_prefix}{s_status}"

    
       

    # ✅ FIX Bug 2: float() cast — Decimal vs float mismatch fix
    last_put   = (
        PaperTrade.objects
        .filter(symbol=symbol, trade_date=selected_date, trade_type='PUT')
        .exclude(result='OPEN')
        .order_by('-exit_time')
        .first()
    )

   
    # 🟢 सबसे पहले मेन (API वाले) रेजिस्टेंस को याद कर लो
    original_eff_res = eff_res  
    
    # ── 1. पॉज़ चेक ──
    is_r_paused = (
        last_put is not None
        and last_put.result == 'SL'
        and (
            float(last_put.entry_strike or 0) == float(eff_res) 
            or float((last_put.entry_strike or 0) + step) == float(eff_res)
        )
    )

    # ── 2. Forced Shift (यहाँ eff_res बदल सकता है, लेकिन original_eff_res 22000 ही रहेगा) ──
    if is_r_paused:
        last_entry_strike = float(last_put.entry_strike or 0)
        actual_sl_strike = last_entry_strike + step
        new_safe_res = actual_sl_strike + step
        
        eff_res = new_safe_res  # eff_res बदल गया
        is_r_paused = False     
        res_status += f" (FORCED SHIFT TO {eff_res})"

    # ── 3. Repeat Shift और Loop ──
    r_entry_val = None
    if not is_r_paused:
        r_entry_val = get_rev_val(eff_res, 'CE')
        
        while r_entry_val: 
            # 🟢 टैग का फैसला: क्या मौजूदा eff_res, असली original_eff_res के बराबर है?
            current_tag = 'R' if eff_res == original_eff_res else 'R_SHIFTED'
            
            r_already_traded = PaperTrade.objects.filter(
                symbol=symbol, trade_date=selected_date, trade_type='PUT',
                trigger_level=current_tag,  # 👈 सिर्फ इस टैग के ट्रेड चेक करेगा
                trigger_price__gte=r_entry_val - tolerance,
                trigger_price__lte=r_entry_val + tolerance,
            ).exists()
            
            is_dangerous_level = PaperTrade.objects.filter(
                Q(entry_strike=eff_res) | Q(entry_strike=eff_res - step), 
                symbol=symbol, trade_date=selected_date,
                trade_type='PUT', result='SL'
            ).exists()
            
            if r_already_traded or is_dangerous_level:
                eff_res = eff_res + step
                res_status += " (SHIFTED UP)"
                r_entry_val = get_rev_val(eff_res, 'CE') 
            else:
                break


    levels["R"]["status"] = res_status
    levels["R"]["strike"] = eff_res
    levels["R"]["entry"]  = r_entry_val                          # ← reuse, no duplicate call
    levels["R"]["target"] = get_rev_val(eff_res - step, 'CE')
    levels["R"]["sl"]     = get_rev_val(eff_res + step, 'CE')
    levels["R"]["tag"]    = 'R' if eff_res == original_eff_res else 'R_SHIFTED'

    # eff_sup is already computed above from Market View Service or LiveSRData


         

    # ✅ FIX Bug 2: float() cast
    last_call   = (
        PaperTrade.objects
        .filter(symbol=symbol, trade_date=selected_date, trade_type='CALL')
        .exclude(result='OPEN')
        .order_by('-exit_time')
        .first()
    )

 
    # 🟢 1. लूप शुरू होने से पहले असली (Main) सपोर्ट को याद रखें
    original_eff_sup = eff_sup  
    
    # ── 1. पॉज़ चेक (Pause Check) ──
    is_s_paused = (
        last_call is not None
        and last_call.result == 'SL'
        and (
            float(last_call.entry_strike or 0) == float(eff_sup) 
            or float((last_call.entry_strike or 0) - step) == float(eff_sup)
        )
    )

    # ── 2. Forced Shift Logic (अगर सपोर्ट पर SL कटा है, तो नीचे शिफ्ट हो जाओ) ──
    if is_s_paused:
        # 1. पता करें कि पिछली एंट्री कहाँ हुई थी? (उदा: 22000)
        last_entry_strike = float(last_call.entry_strike or 0)
        
        # 2. असली SL कहाँ हिट हुआ था? (Entry से 1 step नीचे, उदा: 21950)
        actual_sl_strike = last_entry_strike - step
        
        # 3. नया सुरक्षित सपोर्ट इस SL वाली स्ट्राइक से भी 1 step नीचे होगा (उदा: 21900)
        new_safe_sup = actual_sl_strike - step
        
        eff_sup = new_safe_sup  # हमारा नया सपोर्ट अब यह है
        is_s_paused = False     # बॉट को अन-पॉज़ (Unpause) कर दें
        sup_status += f" (FORCED SHIFT TO {eff_sup})"

    # ── 3. Repeat Shift और 'Skip Bad Level' Logic (while लूप के साथ) ──
    s_entry_val = None
    if not is_s_paused:
        s_entry_val = get_rev_val(eff_sup, 'PE')  # CALL की एंट्री PE के रिवर्सल से मिलती है
        
        while s_entry_val: 
            # 🟢 4. तय करें कि यह मेन लेवल है या शिफ्टेड? (Context Tag)
            current_tag = 'S' if eff_sup == original_eff_sup else 'S_SHIFTED'
            
            # चेक: क्या *इस टैग* के साथ यहाँ पहले ट्रेड हुआ है?
            s_already_traded = PaperTrade.objects.filter(
                symbol=symbol, trade_date=selected_date, trade_type='CALL',
                trigger_level=current_tag,  # 👈 सिर्फ मैचिंग टैग को देखेगा
                trigger_price__gte=s_entry_val - tolerance,
                trigger_price__lte=s_entry_val + tolerance,
            ).exists()
            
            # चेक: क्या यह लेवल खतरनाक है? (यहाँ पहले SL कटा था?)
            # ध्यान दें: सपोर्ट में ऊपर वाला लेवल (eff_sup + step) चेक करते हैं, क्योंकि गिरते हुए मार्केट में SL नीचे हिट होता है
            is_dangerous_level = PaperTrade.objects.filter(
                Q(entry_strike=eff_sup) | Q(entry_strike=eff_sup + step), 
                symbol=symbol, trade_date=selected_date,
                trade_type='CALL', result='SL'
            ).exists()
            
            # 🚀 अगर ट्रेड हो चुका है या लेवल खतरनाक है, तो - step करके नीचे खिसक जाओ!
            if s_already_traded or is_dangerous_level:
                eff_sup = eff_sup - step
                sup_status += " (SHIFTED DOWN)"
                s_entry_val = get_rev_val(eff_sup, 'PE') # नया प्राइस निकालो
            else:
                # लेवल एकदम फ्रेश और सुरक्षित है! लूप से बाहर आ जाओ।
                break
            # end testing================

    levels["S"]["status"] = sup_status
    levels["S"]["strike"] = eff_sup
    levels["S"]["entry"]  = s_entry_val                          # ← reuse
    levels["S"]["target"] = get_rev_val(eff_sup + step, 'PE')
    levels["S"]["sl"]     = get_rev_val(eff_sup - step, 'PE')
    levels["S"]["tag"]    = 'S' if eff_sup == original_eff_sup else 'S_SHIFTED'

    if mv_data:
        levels["scenario_no"] = mv_data.get('scenario_no')
        levels["final_view"]  = mv_data.get('final_view')

    # 💾 Master Levels को Cache (केस) में सेव करें (12 घंटे / 43200 सेकंड)
    try:
        cache.set(cache_key_live, levels, 5)
        cache.set(cache_key_date, levels, 43200)
    except Exception as e:
        print(f"❌ Error caching master_levels: {e}")

    return levels


def get_cached_master_levels(symbol, selected_date=None):
    """
    Master levels को सीधे Cache से लेने का तेज़ तरीका।
    अगर Cache खाली हो, तो अपने-आप कैलकुलेट करके Cache में सेव कर देगा।
    """
    return get_master_levels(symbol, selected_date=selected_date, use_cache=True)

