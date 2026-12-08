# ── Standard Library ──────────────────────────────────────────────
import json
import logging
import math
import re
import time
import traceback
from datetime import date, datetime, timedelta, time as dt_time, timezone as dt_timezone

# ── Third-Party ───────────────────────────────────────────────────
import pytz
import requests
from requests.exceptions import ConnectionError, SSLError, Timeout

# ── Django ────────────────────────────────────────────────────────
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import caches
from django.db.models import Count, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Abs, TruncDate
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.timezone import localtime
from django.views.decorators.cache import cache_page, never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

# ── Local ─────────────────────────────────────────────────────────
from .credentials import access_token
from .management.commands.async_live import (
    get_instrument_from_db,
    run_live_paper_trading,
    update_instrument_store_bulk,
)
from .models import (
    BotSettings,
    InstrumentStore,
    LiveSRData,
    OptionChain,
    PaperTrade,
    SupportResistance,
    SyncControl,
    TempOptionChain,
    TradeLevel,
    TradeStatus,
    TradeType,
    TradingJournal,
    LtpLevels,
    StaticReversal,
    market_view,
)
from .symbol import symbols as ALL_SYMBOLS
from .trade_logic import (
    get_master_levels,
    get_bot_settings,
    invalidate_bot_settings_cache,
    compute_buffered_exit_levels,
)
from django.contrib.auth.decorators import user_passes_test
from django.views.decorators.http import require_POST
from django.contrib.auth.models import User
from django.contrib.auth.decorators import user_passes_test
from django.contrib import messages
from django.contrib.sessions.models import Session
from functools import wraps
from django.utils.module_loading import import_string
from django.conf import settings
from .levels_logic import calculate_eff_res, calculate_eff_sup, parse_status_type
import math

def sanitize_json_data(data):
    """
    यह फंक्शन पूरे डेटा को स्कैन करेगा और जहाँ भी Python का 'Infinity' या 'NaN' मिलेगा,
    उसे 'None' (JSON में null) में बदल देगा ताकि फ्रंटएंड क्रैश न हो।
    """
    if isinstance(data, dict):
        return {k: sanitize_json_data(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [sanitize_json_data(v) for v in data]
    elif isinstance(data, float):
        if math.isinf(data) or math.isnan(data):
            return None  # Infinity को null में बदलें
    return data

def safe_get(url, headers=None, params=None, retries=3, timeout=10):
    """
    API call karne ke liye ek surakshit function jo retries handle karta hai.
    """
    for attempt in range(retries):
        try:
            response = requests.get(
                url,
                headers=headers,
                params=params,
                timeout=timeout
            )
            # Check karein ki response sahi hai ya nahi (e.g. 401, 404, 500)
            response.raise_for_status() 
            return response.json()

        except (SSLError, ConnectionError, Timeout) as e:
            if attempt == retries - 1:
                print(f"Final attempt failed: {e}")
                return None
            time.sleep(1)
        except requests.exceptions.HTTPError as e:
            print(f"HTTP Error occurred: {e}")
            return None
    return None
# ========================================================
# 🚀 SMART CACHE OVERRIDE (FAILOVER MECHANISM)
# ========================================================
class SmartCache:

    def get(self, key, default=None):
        try:
            val = caches['default'].get(key)
            if val is not None:
                return val
        except Exception as e:
            logging.warning(f"Redis Cache Get Error for key '{key}': {e}")
            print(f"Redis Cache Get Error for key '{key}': {e}")
        try:
            val = caches['db_cache'].get(key)
            if val is not None:
                return val
        except Exception as e:
            logging.warning(f"DB Cache Get Error for key '{key}': {e}")
            print(f"DB Cache Get Error for key '{key}': {e}")
        return default

    def set(self, key, value, timeout=None):
        try:
            caches['default'].set(key, value, timeout)
        except Exception as e:
            logger.warning(f"Redis Cache Set Error for key '{key}': {e}")
            print(f"Redis Cache Set Error for key '{key}': {e}")
        try:
            caches['db_cache'].set(key, value, timeout)
        except Exception as e:
            logger.warning(f"DB Cache Set Error for key '{key}': {e}")
            print(f"DB Cache Set Error for key '{key}': {e}")

cache = SmartCache()
# ========================================================
# ── 1. Admin Panel Page ─────────────────────────────────────
import asyncio
from functools import wraps

def admin_only(view_func):
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not request.user.is_superuser:
            return render(request, 'registration/403.html', status=403)
        return view_func(request, *args, **kwargs)

    # async views के लिए
    @wraps(view_func)
    async def _async_wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('login')
        if not request.user.is_superuser:
            return render(request, 'registration/403.html', status=403)
        return await view_func(request, *args, **kwargs)

    if asyncio.iscoroutinefunction(view_func):
        return _async_wrapped_view
    return _wrapped_view

@admin_only
def admin_panel_view(request):
    """Admin control panel — सिर्फ page render करता है, data JS से आता है।"""
    return render(request, 'mystock/admin_panel.html')

from django.contrib.auth import authenticate, login

def login_view(request):
    # अगर यूजर पहले से लॉगिन है, तो उसे सीधे सही पेज पर भेज दें
    if request.user.is_authenticated:
        if request.user.is_superuser:
            return redirect('admin_panel') 
        else:
            return redirect('dashboard') 

    next_url = request.POST.get('next') or request.GET.get('next', '')

    if request.method == 'POST':
        username_or_email = request.POST.get('username', '').strip()
        passw = request.POST.get('password', '')

        # IP Address निकालो
        from mystock.models import LoginLog
        from django.db.models import Q
        from django.contrib.auth.models import User as AuthUser

        def get_client_ip(req):
            x_forwarded = req.META.get('HTTP_X_FORWARDED_FOR')
            if x_forwarded:
                return x_forwarded.split(',')[0].strip()
            return req.META.get('REMOTE_ADDR')

        ip = get_client_ip(request)

        # ── STEP 1: पहले DB में user ढूंढो ──
        user_obj = None
        # पहले exact username से match करो
        try:
            user_obj = AuthUser.objects.get(username=username_or_email)
        except AuthUser.DoesNotExist:
            pass

        # अगर username से नहीं मिला तो email से ढूंढो
        if user_obj is None:
            try:
                user_obj = AuthUser.objects.get(email=username_or_email)
            except AuthUser.DoesNotExist:
                user_obj = None
            except AuthUser.MultipleObjectsReturned:
                user_obj = AuthUser.objects.filter(email=username_or_email).first()

        # ── STEP 2: पासवर्ड चेक करो ──
        if user_obj is not None and user_obj.check_password(passw):
            # पासवर्ड सही है — अब active check करो
            if not user_obj.is_active:
                # ❌ Inactive user log
                LoginLog.objects.create(
                    user=user_obj,
                    username_entered=username_or_email,
                    status='inactive',
                    ip_address=ip,
                )
                return redirect('inactive_account')

            # Active user → normal login flow
            active_sessions = Session.objects.filter(expire_date__gt=timezone.now())
            for session in active_sessions:
                try:
                    session_data = session.get_decoded()
                    if str(user_obj.pk) == str(session_data.get('_auth_user_id')):
                        session.delete()
                except Exception:
                    pass

            # Django's login() को backend चाहिए — manually set करो
            user_obj.backend = 'django.contrib.auth.backends.ModelBackend'
            login(request, user_obj)

            # ✅ Success log
            LoginLog.objects.create(
                user=user_obj,
                username_entered=username_or_email,
                status='success',
                ip_address=ip,
            )

            if next_url:
                return redirect(next_url)

            if user_obj.is_superuser:
                return redirect('admin_panel')
            else:
                return redirect('dashboard')
        else:
            # ❌ Failed log (गलत पासवर्ड / user नहीं मिला)
            LoginLog.objects.create(
                user=user_obj,          # अगर user मिला पर password गलत था
                username_entered=username_or_email,
                status='failed',
                ip_address=ip,
            )
            messages.error(request, "यूज़रनेम/ईमेल या पासवर्ड गलत है।")

    return render(request, 'registration/login.html', {'next': next_url})



def inactive_account_view(request):
    """दिखाता है कि यूज़र का अकाउंट अभी पेंडिंग है।"""
    return render(request, 'registration/inactive_account.html')

# ── 2. Admin Status API ─────────────────────────────────────
@admin_only                          # ← Security fix: पहले यह था ही नहीं!
def admin_status_api(request):
    """सभी loops का status + trade stats + Bot Settings"""

    CACHE_KEY = 'admin_status_api_v1'
    cached = cache.get(CACHE_KEY)
    if cached:
        return JsonResponse(cached)   # ← Cache hit: ~0.01s

    # ── 1. Loop Status ──
    loop_names = ['nifty_loop', 'banknifty_loop', 'finnifty_loop',
                  'midcpnifty_loop', 'others_loop',
                  'nifty_bot', 'banknifty_bot', 'finnifty_bot', 'midcpnifty_bot']
    try:
        existing = {c.name: c.is_active 
                    for c in SyncControl.objects.filter(name__in=loop_names)}
        for name in loop_names:
            if name not in existing:
                ctrl, _ = SyncControl.objects.get_or_create(
                    name=name, defaults={'is_active': True})
                existing[name] = ctrl.is_active
    except Exception:
        existing = {name: False for name in loop_names}

    today = timezone.now().date()

    # ── 2. Trade Stats ──
    stats_qs = (PaperTrade.objects
        .filter(trade_date=today)
        .exclude(result='SKIPPED')
        .aggregate(
            total=Count('id'),
            wins=Count('id', filter=Q(result='TARGET') | Q(result='MANUAL_EXIT', pnl__gt=0)),
            losses=Count('id', filter=Q(result='SL') | Q(result='MANUAL_EXIT', pnl__lt=0)),
            pnl=Sum('pnl')
        ))

    # ── 3. Spot Price — पहले Cache से, फिर DB से (INDEX-friendly query) ──
    current_spot = cache.get('live_nifty_spot_NIFTY')    # bot loop यह set करता है

    if not current_spot:
        # ✅ Time__date की जगह __gte/__lte range — INDEX use होगा
        day_start = timezone.make_aware(datetime.combine(today, dt_time.min))
        latest_oc = (OptionChain.objects
            .filter(Symbol='NIFTY', Time__gte=day_start)  # ← Fast index scan
            .only('Spot_Price')
            .order_by('-Time')
            .first())
        current_spot = float(latest_oc.Spot_Price) if latest_oc else None

    # ── 4. Bot Settings — Cache करें ──
    settings_cache_key = 'bot_settings_v1'
    settings_data = cache.get(settings_cache_key)
    if not settings_data or 'target_buffer' not in settings_data or 'sl_buffer' not in settings_data:
        settings = get_bot_settings()
        settings_data = {
            'target':        settings.default_target,
            'sl':            settings.default_sl,
            'buffer':        settings.reversal_buffer,
            'target_buffer': settings.target_buffer,
            'sl_buffer':     settings.sl_buffer,
            'user_name':     getattr(settings, 'user_name', 'बॉस'),
        }
        cache.set(settings_cache_key, settings_data, 60)  # 1 मिनट cache

    # ── 5. Response build ──
    response_data = {
        'loops': existing,
        'stats': {
            'total':  stats_qs['total']  or 0,
            'wins':   stats_qs['wins']   or 0,
            'losses': stats_qs['losses'] or 0,
            'pnl':    round(stats_qs['pnl'] or 0, 2),
            'spot':   current_spot,
        },
        'settings': settings_data,
    }

    cache.set(CACHE_KEY, response_data, 3)  # 3 सेकंड cache (polling rate से match)
    return JsonResponse(response_data)

# 2. यह नया फंक्शन सबसे नीचे जोड़ दें:
# @login_required
@admin_only
@csrf_exempt
def update_bot_settings_api(request):
    """एडमिन पैनल से सेटिंग्स अपडेट करने के लिए"""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            settings, _ = BotSettings.objects.get_or_create(id=1)
            
            if 'target' in data and data['target'] != '': settings.default_target = float(data['target'])
            if 'sl' in data and data['sl'] != '': settings.default_sl = float(data['sl'])
            if 'buffer' in data and data['buffer'] != '': settings.reversal_buffer = float(data['buffer'])
            if 'target_buffer' in data and data['target_buffer'] != '': settings.target_buffer = float(data['target_buffer'])
            if 'sl_buffer' in data and data['sl_buffer'] != '': settings.sl_buffer = float(data['sl_buffer'])
            if 'user_name' in data: settings.user_name = str(data['user_name'])
            
            settings.save()
            invalidate_bot_settings_cache()
            return JsonResponse({'status': 'success', 'msg': 'Settings Updated Successfully!'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'msg': str(e)})
    return JsonResponse({'status': 'invalid method'})
# @login_required
@admin_only
@csrf_exempt
def close_all_open_trades_api(request):
    """एडमिन पैनल से इमरजेंसी में सभी ओपन ट्रेड्स क्लोज करने के लिए"""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            symbol = data.get('symbol', 'NIFTY').upper()
            
            # करंट स्पॉट प्राइस निकालें
            latest_oc = OptionChain.objects.filter(Symbol__iexact=symbol).order_by('-Time').first()
            if not latest_oc or not latest_oc.Spot_Price:
                return JsonResponse({'status': 'error', 'msg': 'Spot Price नहीं मिला!'})
                
            spot = float(latest_oc.Spot_Price)
            
            # सिर्फ OPEN ट्रेड्स निकालें
            open_trades = list(PaperTrade.objects.filter(symbol=symbol, result="OPEN"))
            count = len(open_trades)
            
            if count == 0:
                return JsonResponse({'status': 'error', 'msg': 'कोई Open Trade नहीं है!'})
            
            now = timezone.now()
            # FIX: N+1 save() की जगह bulk_update — सिर्फ एक DB call
            for trade in open_trades:
                entry = float(trade.entry_spot)
                actual_pnl = (spot - entry) if trade.trade_type == 'CALL' else (entry - spot)
                trade.exit_spot = spot
                trade.exit_time = now
                trade.result    = "MANUAL_EXIT"
                trade.pnl       = round(actual_pnl, 2)

            PaperTrade.objects.bulk_update(
                open_trades, ['exit_spot', 'exit_time', 'result', 'pnl']
            )
                
            return JsonResponse({'status': 'success', 'msg': f'{count} Open Trades Closed at {spot}'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'msg': str(e)})
    return JsonResponse({'status': 'invalid method'})

# @user_passes_test(is_superuser_check, login_url='/dashboard/')
@admin_only
def user_approval_list(request):
    """सभी नॉर्मल यूज़र्स की लिस्ट दिखाने के लिए (सुपरयूज़र को छोड़कर)"""
    from mystock.models import LoginLog

    managed_users = User.objects.filter(is_superuser=False).order_by('-date_joined')

    # हर user का आखिरी login log
    last_logs = {}
    for u in managed_users:
        log = LoginLog.objects.filter(user=u).first()  # ordering=-timestamp से first = latest
        last_logs[u.id] = log

    total_count    = managed_users.count()
    approved_count = managed_users.filter(is_active=True).count()
    pending_count  = managed_users.filter(is_active=False).count()

    return render(request, 'registration/user_approval.html', {
        'managed_users':  managed_users,
        'last_logs':      last_logs,
        'total_count':    total_count,
        'approved_count': approved_count,
        'pending_count':  pending_count,
    })

# @user_passes_test(is_superuser_check, login_url='/dashboard/')
@admin_only
@require_POST
def toggle_user_status(request, user_id):
    """यूज़र का स्टेटस बदलने के लिए (Active / Inactive)"""
    user_to_modify = get_object_or_404(User, id=user_id)
    
    # स्टेटस को टॉगल (उल्टा) करें
    user_to_modify.is_active = not user_to_modify.is_active
    user_to_modify.save()
    
    status_str = "एक्टिवेट (Approved)" if user_to_modify.is_active else "इनएक्टिवेट (Deactivated)"
    messages.success(request, f"यूज़र {user_to_modify.first_name} ({user_to_modify.email}) को सफलतापूर्वक {status_str} कर दिया गया है।")
    
    return redirect('user_approval_list')


# ── Admin: User ka Password Reset (Default: 12345) ──────────────
@admin_only
@require_POST
def admin_reset_password(request, user_id):
    """एडमिन किसी भी यूज़र का पासवर्ड डिफ़ॉल्ट (12345) पर रिसेट कर सकता है"""
    user_to_reset = get_object_or_404(User, id=user_id, is_superuser=False)
    DEFAULT_PASSWORD = "12345"
    user_to_reset.set_password(DEFAULT_PASSWORD)
    user_to_reset.save()
    messages.success(
        request,
        f"✅ {user_to_reset.first_name} ({user_to_reset.username}) का पासवर्ड सफलतापूर्वक डिफ़ॉल्ट (12345) पर रिसेट कर दिया गया है।"
    )
    return redirect('user_approval_list')


# ── User: Apna Password Change ───────────────────────────────────
@login_required(login_url='/accounts/login/')
def change_password(request):
    """यूज़र अपना पुराना पासवर्ड डालकर नया पासवर्ड सेट कर सकता है"""
    from django.contrib.auth import update_session_auth_hash

    if request.method == 'POST':
        old_password    = request.POST.get('old_password', '').strip()
        new_password    = request.POST.get('new_password', '').strip()
        confirm_password = request.POST.get('confirm_password', '').strip()

        # 1. पुराना पासवर्ड सही है?
        if not request.user.check_password(old_password):
            messages.error(request, "❌ पुराना पासवर्ड गलत है।")
            return render(request, 'registration/change_password.html')

        # 2. नया पासवर्ड खाली नहीं होना चाहिए
        if not new_password:
            messages.error(request, "❌ नया पासवर्ड खाली नहीं हो सकता।")
            return render(request, 'registration/change_password.html')

        # 3. दोनों नए पासवर्ड मेल खाने चाहिए
        if new_password != confirm_password:
            messages.error(request, "❌ नया पासवर्ड और कन्फर्म पासवर्ड मेल नहीं खाते।")
            return render(request, 'registration/change_password.html')

        # 4. पासवर्ड अपडेट करें और सेशन बनाए रखें (logout नहीं होगा)
        request.user.set_password(new_password)
        request.user.save()
        update_session_auth_hash(request, request.user)  # लॉगआउट से बचाव

        messages.success(request, "✅ पासवर्ड सफलतापूर्वक बदल दिया गया है!")
        if request.user.is_superuser:
            return redirect('admin_panel')
        return redirect('dashboard')

    return render(request, 'registration/change_password.html')


# ── Git Release API ─────────────────────────────────────────────
import subprocess
import os

# ── Git Release Page (Standalone) ──────────────────────────────
@admin_only
def git_release_page(request):
    """Git Release Manager — अलग standalone page"""
    return render(request, 'mystock/git_release.html')


@admin_only
@csrf_exempt
def git_release_api(request):
    """Admin Panel se Git Release (Tag) banane ke liye API.
    Sirf Superuser hi ise call kar sakta hai.
    Pure Python implementation - no bash/bat script needed.
    """
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'msg': 'Invalid method'}, status=405)

    try:
        data = json.loads(request.body)
        bump_type = data.get('bump_type', '').strip()   # 'major', 'minor', 'patch'
        message   = data.get('message',   '').strip()

        # Validate inputs
        if bump_type not in ('major', 'minor', 'patch'):
            return JsonResponse({'status': 'error', 'msg': "bump_type must be 'major', 'minor', या 'patch'."})
        if not message:
            return JsonResponse({'status': 'error', 'msg': 'Commit message खाली नहीं हो सकता।'})

        # Project root (manage.py की directory)
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        # ── पहले check करो कि कुछ staged है या नहीं ──────────────────
        staged_check = subprocess.run(
            ['git', 'diff', '--cached', '--name-only'],
            capture_output=True, text=True, timeout=10, cwd=project_root
        )
        staged_files = [f.strip() for f in staged_check.stdout.strip().splitlines() if f.strip()]

        if not staged_files:
            # Unstaged changes की list निकालो (info के लिए)
            unstaged = subprocess.run(
                ['git', 'status', '--short'],
                capture_output=True, text=True, timeout=10, cwd=project_root
            )
            return JsonResponse({
                'status': 'no_staged',
                'msg':    '⚠️ कोई भी फाइल staged नहीं है! पहले git add करें।',
                'unstaged_info': unstaged.stdout.strip(),
            })
        # ─────────────────────────────────────────────────────────────

        def run_git(*args, timeout=30):
            """Run a git command and return (returncode, stdout, stderr)."""
            res = subprocess.run(
                ['git'] + list(args),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=project_root,
                encoding='utf-8',
                errors='replace',
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()

        output_lines = []
        output_lines.append('Staged files jo commit hongi:')
        for f in staged_files:
            output_lines.append(f'  + {f}')

        # ── Latest tag ──────────────────────────────────────────────
        rc, latest_tag, _ = run_git('describe', '--tags', '--abbrev=0')
        if rc != 0 or not latest_tag:
            latest_tag = 'v0.0.0'
            output_lines.append('No previous version found. Starting from v0.0.0')
        else:
            output_lines.append(f'Current version: {latest_tag}')

        # ── Version bump ─────────────────────────────────────────────
        version_num = latest_tag.lstrip('v')
        parts = version_num.split('.')
        try:
            major = int(parts[0]) if len(parts) > 0 else 0
            minor = int(parts[1]) if len(parts) > 1 else 0
            patch = int(parts[2]) if len(parts) > 2 else 0
        except (ValueError, IndexError):
            major, minor, patch = 0, 0, 0

        if bump_type == 'major':
            major += 1; minor = 0; patch = 0
        elif bump_type == 'minor':
            minor += 1; patch = 0
        elif bump_type == 'patch':
            patch += 1

        new_version = f'v{major}.{minor}.{patch}'
        output_lines.append(f'New version calculated: {new_version}')

        # ── Git commit ───────────────────────────────────────────────
        rc, commit_out, commit_err = run_git('commit', '-m', message)
        if rc != 0:
            err_detail = commit_err or commit_out
            output_lines.append(f'Commit failed: {err_detail}')
            return JsonResponse({
                'status': 'error',
                'msg':    'Commit failed. See output below.',
                'output': '\n'.join(output_lines),
            })
        output_lines.append(f'Commit successful: {message}')

        # ── Git tag ──────────────────────────────────────────────────
        tag_msg = f'Release {new_version}: {message}'
        rc, tag_out, tag_err = run_git('tag', '-a', new_version, '-m', tag_msg)
        if rc != 0:
            err_detail = tag_err or tag_out
            output_lines.append(f'Tag failed: {err_detail}')
            return JsonResponse({
                'status': 'error',
                'msg':    f'Tag creation failed for {new_version}.',
                'output': '\n'.join(output_lines),
            })
        output_lines.append(f'Tag created: {new_version}')

        # ── Git push ─────────────────────────────────────────────────
        output_lines.append('Pushing to remote...')
        rc1, push_out,  push_err  = run_git('push', timeout=60)
        rc2, ptag_out, ptag_err   = run_git('push', 'origin', new_version, timeout=60)

        if rc1 != 0 or rc2 != 0:
            push_error = push_err or push_out or ptag_err or ptag_out
            output_lines.append(f'Push error: {push_error}')
            return JsonResponse({
                'status': 'error',
                'msg':    'Commit+Tag created but push failed.',
                'output': '\n'.join(output_lines),
            })

        output_lines.append(f'Push successful! {new_version} is live.')

        return JsonResponse({
            'status':       'success',
            'msg':          f'Release {new_version} successfully created!',
            'new_version':  new_version,
            'staged_files': staged_files,
            'output':       '\n'.join(output_lines),
        })

    except subprocess.TimeoutExpired:
        return JsonResponse({'status': 'error', 'msg': 'Script timeout (60s) — git push में देरी हो रही है।'})
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'msg': 'Invalid JSON body।'})
    except Exception as e:
        return JsonResponse({'status': 'error', 'msg': str(e)})


@admin_only
def git_current_version_api(request):
    """वर्तमान git tag (latest version) return करता है।"""
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            ['git', 'describe', '--tags', '--abbrev=0'],
            capture_output=True, text=True, timeout=10, cwd=project_root
        )
        version = result.stdout.strip() if result.returncode == 0 else 'कोई tag नहीं'
        return JsonResponse({'version': version})
    except Exception as e:
        return JsonResponse({'version': '⚠️ Error', 'error': str(e)})


@admin_only
def git_staged_files_api(request):
    """Admin Panel के लिए: अभी staged फाइलों की live list return करता है।"""
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # Staged files (git add की हुई)
        staged_r = subprocess.run(
            ['git', 'diff', '--cached', '--name-status'],
            capture_output=True, text=True, timeout=10, cwd=project_root
        )
        # Unstaged / untracked files (info only)
        status_r = subprocess.run(
            ['git', 'status', '--short'],
            capture_output=True, text=True, timeout=10, cwd=project_root
        )
        staged_lines = [l.strip() for l in staged_r.stdout.strip().splitlines() if l.strip()]
        staged_files = []
        for line in staged_lines:
            parts = line.split('\t', 1)
            status_code = parts[0].strip() if parts else '?'
            fname = parts[1].strip() if len(parts) > 1 else line
            icon = {'A': '🟢', 'M': '🟡', 'D': '🔴', 'R': '🔵'}.get(status_code[0], '⚪')
            staged_files.append({'icon': icon, 'status': status_code, 'file': fname})

        return JsonResponse({
            'staged':        staged_files,
            'staged_count':  len(staged_files),
            'status_short':  status_r.stdout.strip(),
        })
    except Exception as e:
        return JsonResponse({'staged': [], 'staged_count': 0, 'error': str(e)})


# यूजर रजिस्ट्रेशन के लिए एक नया view function:
def register_user(request):
    if request.method == 'POST':
        name = request.POST.get('name')
        email = request.POST.get('email')
        password = request.POST.get('password')

        # चेक करें कि ईमेल पहले से मौजूद तो नहीं है
        if User.objects.filter(username=email).exists():
            messages.error(request, 'यह ईमेल पहले से रजिस्टर्ड है।')
            return redirect('register_user') # अपने URL का नाम डालें

        # यूजर बनाएँ, लेकिन उसे inactive रखें (is_active=False)
        user = User.objects.create_user(
            username=email, 
            email=email, 
            password=password, 
            first_name=name
        )
        user.is_active = False  # ⚠️ इसे False रखने से बिना एडमिन के लॉगिन नहीं होगा
        user.save()

        messages.success(request, 'रजिस्ट्रेशन सफल! एडमिन के अप्रूवल का इंतज़ार करें।')
        return redirect('login') # अपने लॉगिन पेज के URL का नाम डालें

    return render(request, 'registration/register.html')


# Constants
TIME_WINDOW = timedelta(seconds=1)
PAST_WINDOW = timedelta(seconds=2)

def calculate_percentage(change, max_change):
    return (change / max_change) * 100 if max_change > 0 and change else 0

def apply_ranking_styles(all_data, metric):
    if not all_data: 
        return
        
    # चेक करें कि डेटा Dictionary है (Cache से) या Object है (DB से)
    is_dict = isinstance(all_data[0], dict)
    
    # वैल्यू निकालने का हेल्पर
    def get_val(item, key):
        val = item.get(key) if is_dict else getattr(item, key, 0)
        return float(val) if val else 0.0

    ranked = sorted(all_data, key=lambda x: get_val(x, metric), reverse=True)
    base_class = metric.replace('_pct', '_class').replace('_percent', '_class')

    for idx, row in enumerate(ranked[:3]):
        val = get_val(row, metric)
        color = ""
        
        if idx == 0 and val > 0:
            color = "bg-green"
        elif idx == 1:
            if val >= 75:
                color = "bg-red"
            elif 65 <= val < 75:
                color = "bg-yellow"
        elif idx == 2:
            val_2nd = get_val(ranked[1], metric)
            if val_2nd >= 75 and val >= 65:
                color = "bg-yellow"

        # कलर क्लास सेट करें
        if color:
            if is_dict:
                row[base_class] = color
            else:
                setattr(row, base_class, color)

from datetime import timedelta



def _get_nifty_chain_context(symbol='NIFTY'):
    """
    Shared helper — option chain data fetch करता है।
    """
    # 🟢 सीधे मेमोरी (Cache) से लाइव डेटा उठाएं जो Async लूप ने सेव किया है
    live_data = cache.get(f'live_nifty_data_{symbol}')
    spot_price = cache.get(f'live_nifty_spot_{symbol}')

    if live_data and spot_price:
        # print(f"🟢 SUCCESS: {symbol} Data served from Async Cache (0 DB Queries)")
        
        latest_time = live_data[0].get('Time') 
        expiry_date = live_data[0].get('expiry') or live_data[0].get('Expiry_Date')
        
        
        # 🚀 === NEW FIX: अगर Redis से String आई है, तो उसे Date में बदलें === 🚀
        if isinstance(expiry_date, str):
            from datetime import datetime
            try:
                # "YYYY-MM-DD" फॉर्मेट को Date ऑब्जेक्ट में बदलें
                expiry_date = datetime.strptime(expiry_date, '%Y-%m-%d').date()
            except Exception:
                pass

        # 🟢 कलर कोडिंग (Cache वाले Dict डेटा पर)
        all_metrics = [
            'CE_OI_percent', 'CE_Volume_percent', 'CE_COI_percent',
            'PE_OI_percent', 'PE_Volume_percent', 'PE_COI_percent'
        ]
        for metric in all_metrics:
            apply_ranking_styles(live_data, metric)
            
        # आपके display logic के हिसाब से ±15 strikes filter कर लें
        closest_idx = min(range(len(live_data)), key=lambda i: abs(live_data[i]['Strike_Price'] - spot_price))
        display_data = live_data[max(0, closest_idx - 15): min(len(live_data), closest_idx + 16)]
        
        # Spot Divider लॉजिक (Dict Syntax)
        for row in display_data:
            if row['Strike_Price'] > spot_price:
                row['is_spot_divider'] = True
                break
        
        result = (latest_time, spot_price, expiry_date, display_data, live_data)
        return result
    
    else:
        # 🔴 Fallback: जब Cache खाली हो तब Database से डेटा लाएं
        # print(f"🔴 MISS: {symbol} Cache Empty! Fetching from Database (Fallback)")
        
        latest_entry = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').first()
        if not latest_entry:
            return None, None, None, [], {}

        latest_time = latest_entry.Time
        spot_price  = latest_entry.Spot_Price
        expiry_date = latest_entry.Expiry_Date

        NEEDED_FIELDS = [
            'Strike_Price', 'CE_OI', 'CE_OI_percent', 'CE_Volume', 'CE_Volume_percent',
            'CE_COI', 'CE_COI_percent', 'CE_LTP', 'CE_IV', 'CE_Delta',
            'PE_OI', 'PE_OI_percent', 'PE_Volume', 'PE_Volume_percent',
            'PE_COI', 'PE_COI_percent', 'PE_LTP', 'PE_IV', 'PE_Delta',
            'Reversl_Ce', 'Reversl_Pe', 'Spot_Price', 'Time', 'Symbol', 'Lot_size',
        ]
        
        from datetime import timedelta
        TIME_WINDOW = timedelta(seconds=1)
        all_data = list(
            OptionChain.objects.filter(
                Symbol=symbol,
                Time__range=(latest_time - TIME_WINDOW, latest_time + TIME_WINDOW)
            ).only(*NEEDED_FIELDS).order_by('Strike_Price')
        )

        all_metrics = [
            'CE_OI_percent', 'CE_Volume_percent', 'CE_COI_percent',
            'PE_OI_percent', 'PE_Volume_percent', 'PE_COI_percent'
        ]
        for metric in all_metrics:
            apply_ranking_styles(all_data, metric)

        display_data = []
        if all_data:
            closest_idx = min(range(len(all_data)), key=lambda i: abs(all_data[i].Strike_Price - spot_price))
            display_data = all_data[max(0, closest_idx - 15): min(len(all_data), closest_idx + 16)]
            
            for row in display_data:
                if row.Strike_Price > spot_price:
                    row.is_spot_divider = True
                    break

        result = (latest_time, spot_price, expiry_date, display_data, all_data)
        return result


def get_weakness_percentage(symbol, base_strike, target_strike, side):
    """
    Returns weakness percentage for target_strike or 2nd highest peak.
    Uses fast cache first (0ms), then indexed DB lookup (1-5ms).
    """
    side = side.upper()
    target = float(target_strike) if (target_strike and target_strike != base_strike) else None

    # 1. Try cache (live_nifty_data_{symbol})
    from django.core.cache import cache
    live_data = cache.get(f'live_nifty_data_{symbol}')
    if live_data and isinstance(live_data, list):
        if target:
            for r in live_data:
                sp = float(r.get('Strike_Price') or 0)
                if abs(sp - target) < 0.1:
                    oi_p = float(r.get(f'{side}_OI_percent') or 0)
                    vol_p = float(r.get(f'{side}_Volume_percent') or 0)
                    pct = max(oi_p, vol_p)
                    if pct > 0:
                        return round(pct, 1)
        else:
            pcts = []
            for r in live_data:
                oi_p = float(r.get(f'{side}_OI_percent') or 0)
                vol_p = float(r.get(f'{side}_Volume_percent') or 0)
                p = max(oi_p, vol_p)
                if 70.0 <= p < 99.9:
                    pcts.append(p)
            if pcts:
                return round(max(pcts), 1)

    # 2. Try fast indexed query in OptionChain DB
    try:
        from .models import OptionChain
        from django.utils import timezone
        from datetime import timedelta
        now = timezone.now()
        sym_upper = symbol.upper()
        if target:
            row = (
                OptionChain.objects
                .filter(Symbol=sym_upper, Strike_Price=target, Time__gte=now - timedelta(hours=2))
                .order_by('-Time')
                .values(f'{side}_OI_percent', f'{side}_Volume_percent')
                .first()
            )
            if not row:
                row = (
                    OptionChain.objects
                    .filter(Symbol=sym_upper, Strike_Price=target, Time__gte=now - timedelta(days=2))
                    .order_by('-Time')
                    .values(f'{side}_OI_percent', f'{side}_Volume_percent')
                    .first()
                )
            if row:
                oi_p = float(row.get(f'{side}_OI_percent') or 0)
                vol_p = float(row.get(f'{side}_Volume_percent') or 0)
                pct = max(oi_p, vol_p)
                if pct > 0:
                    return round(pct, 1)
    except Exception:
        pass
    return 0.0


def format_market_sr_status(raw_status, base_strike, target_strike, pct=0.0, is_shifted=False):
    """
    Formats S/R status string:
    - Strips legacy 'Case XX' completely.
    - Appends percentage e.g. '(96.5%)' if WTB or WTT.
    - Appends target strike e.g. '→ 25200' if applicable.
    - Adds 'SHIFTED ' prefix if shifted.
    """
    import re
    s = str(raw_status or 'STRONG').strip()
    s = re.sub(r'\(?Case\s*\d+\)?', '', s, flags=re.I).strip()
    s = re.sub(r'→\s*\d+', '', s).strip()
    s = re.sub(r'\(\s*\d+(?:\.\d+)?%\s*\)', '', s).strip()
    s = re.sub(r'\b\d+(?:\.\d+)?%', '', s).strip()
    s = s.strip()
    if not s:
        s = 'STRONG'

    prefix = ''
    if is_shifted and not s.upper().startswith('SHIFTED'):
        prefix = 'SHIFTED '

    pct_str = ''
    if s.upper() in ('WTB', 'WTT') and pct and pct > 0:
        p_val = round(pct, 1)
        p_text = f'{int(p_val)}%' if p_val == int(p_val) else f'{p_val:.1f}%'
        pct_str = f' ({p_text})'

    target_str = ''
    if target_strike and target_strike != base_strike and s.upper() in ('WTB', 'WTT'):
        target_str = f' → {int(target_strike)}'

    return f'{prefix}{s}{pct_str}{target_str}'.strip()


@login_required
def option_chain_dashboard(request):
    """
    FIX: Page load पर अब कोई DB query नहीं।
    पहले _get_nifty_chain_context() 4-5 queries करता था →
    Render/NeonDB पर हर query ~100ms = 400-500ms page load।

    अब: empty shell return करो (instant) → JS/AJAX table load करे।
    """
    # Monika के लिए logged-in user का नाम
    u = request.user
    monika_user_name = (u.first_name.strip() if u.first_name and u.first_name.strip()
                        else u.username.strip() if u.is_authenticated else '')
    return render(request, 'mystock/dashboard.html', {
        'data': [],
        'latest_time': None,
        'spot': None,
        'expiry_date': None,
        'monika_user_name': monika_user_name,
    })
def _get_all_strikes_reversal_base(symbol, today_date):
    """
    9:20 (9:18 - 9:22) window के दौरान सभी स्ट्राइक्स की Reversal Value को cache करता है।
    अगर इस window में कोई डेटा नहीं है, तो आज के दिन का सबसे पहला available डेटा ले लेता है।
    Return format: { strike_price: {'ce': base_val, 'pe': base_val} }
    """
    cache_key = f"all_strikes_reversal_base_{symbol}_{today_date}_v4"
    cached_data = cache.get(cache_key)
    if cached_data is not None:
        return cached_data

    IST_tz = pytz.timezone('Asia/Kolkata')
    window_start = timezone.make_aware(datetime.combine(today_date, dt_time(9, 18)), IST_tz)
    window_end   = timezone.make_aware(datetime.combine(today_date, dt_time(9, 22)), IST_tz)
    end_of_day   = timezone.make_aware(datetime.combine(today_date, dt_time(23, 59, 59)), IST_tz)

    base_data = {}
    
    # 1. Try to get data within 9:18 to 9:22
    qs = OptionChain.objects.filter(
        Symbol=symbol, Time__gte=window_start, Time__lte=window_end
    ).order_by('Time').values('Strike_Price', 'Reversl_Ce', 'Reversl_Pe')

    # 2. Fallback: If no data in 9:20 window, get earliest data available today
    if not qs.exists():
        day_start = timezone.make_aware(datetime.combine(today_date, dt_time(9, 0)), IST_tz)
        qs = OptionChain.objects.filter(
            Symbol=symbol, Time__gte=day_start, Time__lte=end_of_day
        ).order_by('Time').values('Strike_Price', 'Reversl_Ce', 'Reversl_Pe')

    for row in qs:
        sp = float(row['Strike_Price'])
        if sp not in base_data:
            base_data[sp] = {'ce': 0.0, 'pe': 0.0}
            
        r_ce = row.get('Reversl_Ce')
        r_pe = row.get('Reversl_Pe')
        
        if base_data[sp]['ce'] == 0.0 and r_ce:
            try:
                val_ce = float(r_ce)
                if math.isfinite(val_ce) and 0 < val_ce < 1000000:
                    base_data[sp]['ce'] = val_ce
            except (ValueError, TypeError):
                pass
            
        if base_data[sp]['pe'] == 0.0 and r_pe:
            try:
                val_pe = float(r_pe)
                if math.isfinite(val_pe) and 0 < val_pe < 1000000:
                    base_data[sp]['pe'] = val_pe
            except (ValueError, TypeError):
                pass

    # Cache if we have data
    now_ist = datetime.now(IST_tz)
    if base_data:
        seconds_till_close = max(300, int((datetime.combine(today_date, dt_time(18, 0)) - datetime.combine(today_date, now_ist.time())).total_seconds()))
        cache.set(cache_key, base_data, timeout=seconds_till_close)

    return base_data


_SNAPSHOT_30M_CACHE = {}

def _calculate_30m_gainers(symbol, display_data, latest_time, expiry_date=None):
    """
    मार्केट प्राइस से ±15 स्ट्राइक (display_data) के VOL और OI को कंपेयर करता है:
    - 09:15 से 15:30 तक ही काम करता है।
    - 09:15 से 09:45 (पहले 30 मिनट): आज के 09:15 (ओपनिंग) डेटा से तुलना करता है।
    - 09:45 के बाद: ठीक 30 मिनट पुराने रोलिंग डेटा से तुलना करता है (हमेशा आज के दिन का)।
    - 30 सेकंड के इन-मेमोरी और रेडिस कैश का उपयोग करता है।
    """
    if not display_data or not latest_time:
        return

    IST = pytz.timezone('Asia/Kolkata')
    if timezone.is_aware(latest_time):
        latest_time_ist = timezone.localtime(latest_time, IST)
    else:
        latest_time_ist = IST.localize(latest_time)

    cur_date = latest_time_ist.date()
    cur_time = latest_time_ist.time()

    market_open_time = dt_time(9, 15, 0)
    market_close_time = dt_time(15, 30, 0)
    threshold_30m = dt_time(9, 45, 0)

    # 15:30 तक ही ये काम करे (और 09:15 से पहले नहीं)
    if cur_time < market_open_time or cur_time > market_close_time:
        return

    now_ts = time.time()
    sym_upper = symbol.upper()
    cache_key = f"{sym_upper}_{expiry_date}" if expiry_date else sym_upper
    cache_entry = _SNAPSHOT_30M_CACHE.get(cache_key)

    # 1. L1 (Memory) या L2 (Redis) से डेटा जांचें
    if not cache_entry or (now_ts - cache_entry.get('ts', 0) > 30):
        shared_cached = cache.get(f"snapshot_30m_{cache_key}")
        if shared_cached:
            _SNAPSHOT_30M_CACHE[cache_key] = shared_cached
            cache_entry = shared_cached

    # 2. अगर दोनों कैश में नहीं है, तभी केवल 1 बार डेटाबेस से लाएं
    if not cache_entry or (now_ts - cache_entry.get('ts', 0) > 30):
        today_open_dt = IST.localize(datetime.combine(cur_date, market_open_time))
        is_initial_period = (cur_time < threshold_30m)

        if is_initial_period:
            # 🟢 9:15 से 9:45 (पहला आधा घंटा): आज का सबसे पहला उपलब्ध 9:15 का रिकॉर्ड लें
            qs = OptionChain.objects.filter(
                Symbol=sym_upper,
                Time__gte=today_open_dt,
                Time__lte=latest_time
            )
            if expiry_date:
                qs = qs.filter(Expiry_Date=expiry_date)
            time_rec = qs.order_by('Time').only('Time').first()
        else:
            # 🟢 9:45 के बाद (30 मिनट होने के बाद): ठीक 30 मिनट पुराना रिकॉर्ड (सिर्फ आज का)
            target_time = latest_time - timedelta(minutes=30)
            qs = OptionChain.objects.filter(
                Symbol=sym_upper,
                Time__gte=today_open_dt,
                Time__lte=target_time
            )
            if expiry_date:
                qs = qs.filter(Expiry_Date=expiry_date)
            time_rec = qs.order_by('-Time').only('Time').first()

            # Fallback: यदि 30m पुराना न मिले तो आज का 9:15 का पहला रिकॉर्ड
            if not time_rec:
                qs_fallback = OptionChain.objects.filter(
                    Symbol=sym_upper,
                    Time__gte=today_open_dt,
                    Time__lte=latest_time
                )
                if expiry_date:
                    qs_fallback = qs_fallback.filter(Expiry_Date=expiry_date)
                time_rec = qs_fallback.order_by('Time').only('Time').first()

        rows_30m_map = {}
        if time_rec:
            window = timedelta(seconds=5)
            strikes = [
                float(row.Strike_Price if hasattr(row, 'Strike_Price') else row['Strike_Price'])
                for row in display_data
            ]
            q_rows = OptionChain.objects.filter(
                Symbol=sym_upper,
                Time__range=(time_rec.Time - window, time_rec.Time + window),
                Strike_Price__in=strikes
            ).values(
                'Strike_Price',
                'CE_OI', 'CE_OI_percent', 'CE_Volume', 'CE_Volume_percent',
                'PE_OI', 'PE_OI_percent', 'PE_Volume', 'PE_Volume_percent'
            )
            for qr in q_rows:
                rows_30m_map[float(qr['Strike_Price'])] = qr

        new_entry = {
            'ts': now_ts,
            'time': time_rec.Time if time_rec else None,
            'is_initial': is_initial_period,
            'data': rows_30m_map
        }
        _SNAPSHOT_30M_CACHE[cache_key] = new_entry
        try:
            cache.set(f"snapshot_30m_{cache_key}", new_entry, timeout=30)
        except Exception:
            pass
        cache_entry = new_entry

    old_data = cache_entry.get('data') or {}
    if not old_data:
        return

    is_init = cache_entry.get('is_initial', False)
    time_label = "9:15 से" if is_init else "30m पहले"

    metrics = [
        ('CE_OI', 'CE_OI_percent', 'CE_OI_gainer'),
        ('CE_Volume', 'CE_Volume_percent', 'CE_VOL_gainer'),
        ('PE_OI', 'PE_OI_percent', 'PE_OI_gainer'),
        ('PE_Volume', 'PE_Volume_percent', 'PE_VOL_gainer'),
    ]

    def _fmt_diff_pct(p):
        p_round = round(p, 1)
        return f"{int(p_round)}%" if p_round == int(p_round) else f"{p_round:.1f}%"

    for val_key, pct_key, attr_name in metrics:
        diff_list = []
        for row in display_data:
            sp = float(row.Strike_Price if hasattr(row, 'Strike_Price') else row['Strike_Price'])
            old_r = old_data.get(sp)
            if not old_r:
                continue

            cur_val = float(getattr(row, val_key) if hasattr(row, val_key) else (row.get(val_key) or 0)) or 0
            old_val = float(old_r.get(val_key) or 0)
            cur_pct = float(getattr(row, pct_key) if hasattr(row, pct_key) else (row.get(pct_key) or 0)) or 0
            old_pct = float(old_r.get(pct_key) or 0)

            diff = cur_val - old_val
            if diff > 0:
                pct_diff = cur_pct - old_pct
                diff_list.append({
                    'row': row,
                    'sp': sp,
                    'diff': diff,
                    'cur_val': cur_val,
                    'old_val': old_val,
                    'cur_pct': cur_pct,
                    'old_pct': old_pct,
                    'pct_diff': pct_diff,
                })

        if not diff_list:
            continue

        diff_list.sort(key=lambda x: x['diff'], reverse=True)
        top1 = diff_list[0]
        top1_diff = top1['diff']

        # Rank 1: 100% / diff in %
        p1_str = _fmt_diff_pct(top1['pct_diff'])
        top1_data = {
            'rank': 1,
            'rel_pct': "100%",
            'pct_diff': p1_str,
            'text': f"100% / {p1_str}",
            'title': f"Rank 1 ({time_label}: {int(top1['old_val']):,} ({top1['old_pct']}%) -> अब: {int(top1['cur_val']):,} ({top1['cur_pct']}%) | बढ़त: +{int(top1['diff']):,})"
        }
        if hasattr(top1['row'], 'Strike_Price'):
            setattr(top1['row'], attr_name, top1_data)
        else:
            top1['row'][attr_name] = top1_data

        # Rank 2: ((diff2 / diff1) * 100)% / diff in %
        if len(diff_list) > 1 and top1_diff > 0:
            top2 = diff_list[1]
            rel_val = round((top2['diff'] / top1_diff) * 100, 2)
            rel_str = f"{int(rel_val)}%" if rel_val == int(rel_val) else f"{rel_val:.2f}%"
            p2_str = _fmt_diff_pct(top2['pct_diff'])
            top2_data = {
                'rank': 2,
                'rel_pct': rel_str,
                'pct_diff': p2_str,
                'text': f"{rel_str} / {p2_str}",
                'title': f"Rank 2 ({time_label}: {int(top2['old_val']):,} ({top2['old_pct']}%) -> अब: {int(top2['cur_val']):,} ({top2['cur_pct']}%) | बढ़त: +{int(top2['diff']):,})"
            }
            if hasattr(top2['row'], 'Strike_Price'):
                setattr(top2['row'], attr_name, top2_data)
            else:
                top2['row'][attr_name] = top2_data


@login_required
def table_update_api(request):

    """
    AJAX table refresh — shared helper + ETag cache.
    
    अगर data नहीं बदला तो 304 Not Modified return होगा (0 bytes transfer)।
    पहले हर 5 सेकंड 125KB भेजता था — अब सिर्फ तब जब data नया हो।
    """
    # 🔵 symbol param support — dashboard symbol switcher के लिए
    VALID_SYMBOLS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
    symbol = request.GET.get('symbol', 'NIFTY').upper()
    if symbol not in VALID_SYMBOLS:
        symbol = 'NIFTY'

    latest_time, spot_price, expiry_date, display_data, all_data = _get_nifty_chain_context(symbol)

    if latest_time is None:
        return HttpResponse("")

    # ETag चेक (सेम रहेगा)
    etag = f'"{latest_time.strftime("%Y%m%d%H%M%S")}"'
    if request.META.get('HTTP_IF_NONE_MATCH') == etag:
        return HttpResponse(status=304)

    # 🟢 Cache से Totals लें (symbol-specific)
    totals = cache.get(f'live_nifty_totals_{symbol}')

    if not totals:
        # Fallback: DB से
        totals = OptionChain.objects.filter(
            Symbol=symbol,
            Time__range=(latest_time - TIME_WINDOW, latest_time + TIME_WINDOW)
        ).aggregate(
            total_ce_oi=Sum('CE_OI'),
            total_pe_oi=Sum('PE_OI'),
            total_ce_coi=Sum('CE_COI'),
            total_pe_coi=Sum('PE_COI')
        )
        # अगली request के लिए cache में save करें (30 सेकंड)
        if totals:
            cache.set(f'live_nifty_totals_{symbol}', totals, 30)

    # 🟢 Calculate % change of reversal values from 9:20 base
    today_date = latest_time.date() if timezone.is_aware(latest_time) else timezone.make_aware(latest_time).date()

    # 🟢 SR Data from Market View Service (Cache / Database)
    mv_data = cache.get(f'market_view_{symbol}')
    if not mv_data:
        mv_data = cache.get(f'prev_market_view_entry_{symbol}')
    if not mv_data and expiry_date:
        mv_data = cache.get(f'prev_market_view_entry_{symbol}_{expiry_date}')

    if not mv_data:
        import datetime as dt_mod
        start_ms = int(dt_mod.datetime.combine(today_date, dt_mod.time.min).timestamp() * 1000)
        end_ms = int(dt_mod.datetime.combine(today_date, dt_mod.time.max).timestamp() * 1000)

        mv_obj = (
            market_view.objects
            .filter(underlyingAsset__iexact=symbol, ltt_index__range=(start_ms, end_ms))
            .order_by('-ltt_index')
            .first()
        )
        if not mv_obj:
            mv_obj = market_view.objects.filter(underlyingAsset__iexact=symbol).order_by('-ltt_index').first()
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

    if mv_data:
        r_strike = float(mv_data.get('resistance_strike') or 0)
        s_strike = float(mv_data.get('support_strike') or 0)
        safe_top = float(mv_data.get('safe_top_strike') or 0)
        safe_bot = float(mv_data.get('safe_bottom_strike') or 0)
        r_status = str(mv_data.get('resistance_status') or 'STRONG')
        s_status = str(mv_data.get('support_status') or 'STRONG')
        r_target = float(mv_data.get('resistance_status_strike') or 0)
        s_target = float(mv_data.get('support_status_strike') or 0)
        scenario_no = mv_data.get('scenario_no') or 0
        final_view = mv_data.get('final_view') or ''
        safe_top_price = mv_data.get('safe_top_price')
        safe_bottom_price = mv_data.get('safe_bottom_price')

        # trade_logic के get_master_levels से entry levels और shifts लें
        master_levels = None
        try:
            master_levels = get_master_levels(symbol, today_date, use_cache=True)
        except Exception:
            pass

        r_entry = master_levels["R"].get("entry") if (master_levels and master_levels.get("R")) else safe_top_price
        s_entry = master_levels["S"].get("entry") if (master_levels and master_levels.get("S")) else safe_bottom_price

        r_pct = float(mv_data.get('resistance_percent') or 0.0)
        s_pct = float(mv_data.get('support_percent') or 0.0)
        if r_pct <= 0 and r_status in ['WTB', 'WTT']:
            r_pct = get_weakness_percentage(symbol, r_strike, r_target, 'CE')
        if s_pct <= 0 and s_status in ['WTB', 'WTT']:
            s_pct = get_weakness_percentage(symbol, s_strike, s_target, 'PE')

        is_r_shifted = bool(mv_data.get('resistance_is_shifted'))
        is_s_shifted = bool(mv_data.get('support_is_shifted'))

        if not is_r_shifted:
            r_shift_text = str(mv_data.get('resistance_shifting_status') or '')
            if "SHIFTED" in r_shift_text.upper():
                is_r_shifted = True
            elif r_shift_text == 'Continue':
                last_r_evt = market_view.objects.filter(
                    underlyingAsset__iexact=symbol
                ).exclude(resistance_shifting_status__in=['Continue', None, '']).order_by('-ltt_index').values_list('resistance_shifting_status', flat=True).first()
                if last_r_evt and "SHIFTED" in last_r_evt.upper():
                    is_r_shifted = True

        if not is_s_shifted:
            s_shift_text = str(mv_data.get('support_shifting_status') or '')
            if "SHIFTED" in s_shift_text.upper():
                is_s_shifted = True
            elif s_shift_text == 'Continue':
                last_s_evt = market_view.objects.filter(
                    underlyingAsset__iexact=symbol
                ).exclude(support_shifting_status__in=['Continue', None, '']).order_by('-ltt_index').values_list('support_shifting_status', flat=True).first()
                if last_s_evt and "SHIFTED" in last_s_evt.upper():
                    is_s_shifted = True

        if master_levels:
            if "SHIFTED" in str(master_levels.get("R", {}).get("status", "")).upper():
                is_r_shifted = True
            if "SHIFTED" in str(master_levels.get("S", {}).get("status", "")).upper():
                is_s_shifted = True

        res_status = format_market_sr_status(r_status, r_strike, r_target, r_pct, is_r_shifted)
        sup_status = format_market_sr_status(s_status, s_strike, s_target, s_pct, is_s_shifted)

        sr_data = {
            'resistance_strike': r_strike or safe_top,
            'resistance_status': res_status,
            'supprt_strike': s_strike or safe_bot,
            'support_strike': s_strike or safe_bot,
            'supprt_status': sup_status,
            'support_status': sup_status,
            'scenario_no': scenario_no,
            'final_view': final_view,
            'safe_top_strike': safe_top,
            'safe_bottom_strike': safe_bot,
            'safe_top_price': safe_top_price,
            'safe_bottom_price': safe_bottom_price,
            'r_entry': r_entry,
            's_entry': s_entry,
        }
    else:
        # 🟢 सुरक्षित फॉलबैक: market_view में भी डेटा न हो तो सुरक्षित डिफ़ॉल्ट डिक्शनरी
        sr_data = {
            'resistance_strike': 0,
            'resistance_status': 'Waiting...',
            'supprt_strike': 0,
            'support_strike': 0,
            'supprt_status': 'Waiting...',
            'support_status': 'Waiting...',
            'scenario_no': 0,
            'final_view': '',
            'safe_top_strike': 0,
            'safe_bottom_strike': 0,
            'safe_top_price': None,
            'safe_bottom_price': None,
            'r_entry': None,
            's_entry': None,
        }

    try:
        base_reversals = _get_all_strikes_reversal_base(symbol, today_date)
    except Exception as e:
        print(f"Error fetching base reversals [{symbol}]: {e}")
        base_reversals = {}
        
    for row in display_data:
        sp = float(row.Strike_Price) if hasattr(row, 'Strike_Price') else float(row['Strike_Price'])
        
        ce_rev = row.Reversl_Ce if hasattr(row, 'Reversl_Ce') else row['Reversl_Ce']
        pe_rev = row.Reversl_Pe if hasattr(row, 'Reversl_Pe') else row['Reversl_Pe']
        
        ce_pct = None
        pe_pct = None
        
        if sp in base_reversals:
            base_ce = base_reversals[sp]['ce']
            base_pe = base_reversals[sp]['pe']
            
            if base_ce > 0 and ce_rev:
                try:
                    val_ce = float(ce_rev)
                    if math.isfinite(val_ce) and val_ce > 0:
                        res = ((val_ce - base_ce) / base_ce) * 100
                        if math.isfinite(res):
                            ce_pct = round(res, 2)
                except (ValueError, TypeError):
                    pass
            if base_pe > 0 and pe_rev:
                try:
                    val_pe = float(pe_rev)
                    if math.isfinite(val_pe) and val_pe > 0:
                        res = ((val_pe - base_pe) / base_pe) * 100
                        if math.isfinite(res):
                            pe_pct = round(res, 2)
                except (ValueError, TypeError):
                    pass
                
        # Inject custom attributes
        if hasattr(row, 'Strike_Price'):
            row.CE_Rev_Pct = ce_pct
            row.PE_Rev_Pct = pe_pct
        else:
            row['CE_Rev_Pct'] = ce_pct
            row['PE_Rev_Pct'] = pe_pct

    # 🟢 30-मिनट VOL और OI Gainer कैलकुलेशन (±15 स्ट्राइक्स के लिए)
    try:
        _calculate_30m_gainers(symbol, display_data, latest_time, expiry_date)
    except Exception as e:
        print(f"Error in _calculate_30m_gainers [{symbol}]: {e}")

    context = {
        'data': display_data,
        'latest_time': latest_time,
        'spot': spot_price,
        'expiry_date': expiry_date,
        'sr_data': sr_data,
        **totals  # Dictionary के रूप में totals पास करें
    }
    # (render context और response return करें)
    response = render(request, 'mystock/table_partial.html', context)
    response['ETag'] = etag
    response['Cache-Control'] = 'no-cache'
    response['Vary'] = 'Accept-Encoding'   # GZip के साथ correct caching
    return response


@login_required
def toggle_sync(request, loop_name):
    """Loop चालू/बंद करने का API — FIX: .get() → get_or_create() (DoesNotExist crash fix)"""
    if request.method != "POST":
        return JsonResponse({"error": "Invalid method"}, status=405)

    allowed = ['nifty_loop', 'banknifty_loop', 'finnifty_loop',
               'midcpnifty_loop', 'others_loop',
               'nifty_bot', 'banknifty_bot', 'finnifty_bot', 'midcpnifty_bot']
    if loop_name not in allowed:
        return JsonResponse({"error": f"Unknown loop: {loop_name}"}, status=400)

    # FIX: पहले .get() था जो DoesNotExist exception देता था अगर record DB में नहीं था
    ctrl, _ = SyncControl.objects.get_or_create(name=loop_name, defaults={'is_active': True})
    ctrl.is_active = not ctrl.is_active
    ctrl.save()

    return JsonResponse({
        "loop": loop_name,
        "is_active": ctrl.is_active,
        "status": "ok"
    })

@cache_page(10) 
def all_stocks_dashboard(request):
    """हर symbol की latest SR entry — 60s cache से fast response"""
    CACHE_KEY = 'all_stocks_data'
    cached = cache.get(CACHE_KEY)
    if cached is not None:
        return render(request, 'mystock/all_stocks.html', {'stocks_data': cached})

    newest = SupportResistance.objects.filter(
        Symbol=OuterRef('Symbol')
    ).order_by('-Time')

    latest_data = list(SupportResistance.objects.filter(
        id=Subquery(newest.values('id')[:1])
    ).exclude(Reversl_Ce__lte=0.01).exclude(Reversl_Ce__isnull=True
    ).exclude(Reversl_Pe__lte=0.01).exclude(Reversl_Pe__isnull=True
    ).order_by('Symbol'))

    cache.set(CACHE_KEY, latest_data, 60)
    return render(request, 'mystock/all_stocks.html', {'stocks_data': latest_data})
@login_required
def stock_search_view(request):
    """
    Search view with Smart Expiry Logic and Auto-Refresh support.
    Reads data from TempOptionChain table.
    """
    # 1. सिंबल प्राप्त करें (डिफ़ॉल्ट NIFTY)
    symbol = request.GET.get('symbol', 'BANKNIFTY').upper()
    
    # URL से एक्सपायरी (अगर है तो)
    url_expiry = request.GET.get('expiry', '')

    # 2. SMART EXPIRY FETCH
    # expiry_list = async_to_sync(get_smart_expiry)(symbol)
    s_key, lot_size, s_expiries = async_to_sync(get_instrument_from_db)(symbol)
    expiry_list = s_expiries if s_expiries else expiry_list
    expiry_list.sort()  # एक्सपायरी को सॉर्ट कर दें ताकि UI में भी सॉर्टेड दिखे


    # 3. EXPIRY SELECTION LOGIC
    if url_expiry and url_expiry in expiry_list:
        selected_expiry = url_expiry
    else:
        selected_expiry = expiry_list[0] if expiry_list else ''

    # 4. AJAX Check
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    # 5. DATA FETCHING FROM DB (TempOptionChain)
    queryset = TempOptionChain.objects.filter(Symbol=symbol).order_by('Strike_Price')
    
    if selected_expiry:
        queryset = queryset.filter(Expiry_Date=selected_expiry)

    latest_data = list(queryset)

    spot_price = 0
    latest_time = None
    lot_size = 1
    display_data = []
    
    # टोटल्स के लिए वेरिएबल्स
    total_ce_oi = 0
    total_pe_oi = 0
    total_ce_coi = 0
    total_pe_coi = 0

    if latest_data:
        first_row = latest_data[0]
        spot_price = first_row.Spot_Price
        latest_time = first_row.Time
        lot_size = first_row.Lot_size

        # 6. RANKING & COLOR LOGIC (Dashboard जैसा)
        metrics = ['CE_OI_percent', 'CE_Volume_percent', 'CE_COI_percent',
                   'PE_OI_percent', 'PE_Volume_percent', 'PE_COI_percent']
        
        for metric in metrics:
            apply_ranking_styles(latest_data, metric)
        # for metric in metrics:
        #     ranked = sorted(latest_data, key=lambda x: getattr(x, metric) or 0, reverse=True)
        #     base_class = metric.replace('_percent', '_class')
            
        #     if len(ranked) > 0: 
        #         setattr(ranked[0], base_class, "bg-green")
            
        #     if len(ranked) > 1:
        #         val2 = getattr(ranked[1], metric) or 0
        #         if val2 >= 75: 
        #             setattr(ranked[1], base_class, "bg-red")
            
        #     if len(ranked) > 2:
        #         val3 = getattr(ranked[2], metric) or 0
        #         if val3 >= 65: 
        #             setattr(ranked[2], base_class, "bg-yellow")

        # 7. TOTAL OI AND COI CALCULATION (पूरे डेटा का टोटल)
        total_ce_oi = sum(row.CE_OI or 0 for row in latest_data)
        total_pe_oi = sum(row.PE_OI or 0 for row in latest_data)
        total_ce_coi = sum(row.CE_COI or 0 for row in latest_data)
        total_pe_coi = sum(row.PE_COI or 0 for row in latest_data)

        # 8. WINDOW FILTERING (±15 Strikes around Spot Price)
        closest_obj = min(latest_data, key=lambda x: abs(x.Strike_Price - spot_price))
        closest_idx = latest_data.index(closest_obj)
        
        start_idx = max(0, closest_idx - 15)
        end_idx = min(len(latest_data), closest_idx + 16)
        
        display_data = latest_data[start_idx : end_idx]

        # 9. SPOT DIVIDER LOGIC
        for row in display_data:
            if row.Strike_Price > spot_price:
                row.is_spot_divider = True 
                break
    
    # 🟢 30-मिनट VOL और OI Gainer कैलकुलेशन
    try:
        _calculate_30m_gainers(symbol, display_data, latest_time, selected_expiry)
    except Exception as e:
        print(f"Error in _calculate_30m_gainers [search_dashboard]: {e}")

    context = {
        'data': display_data, 
        'symbol': symbol, 
        'expiry': selected_expiry, 
        'spot': spot_price, 
        'latest_time': latest_time,
        'Lot_size': lot_size,
        'all_symbols': ALL_SYMBOLS,
        'expiry_list': expiry_list,
        # कॉन्टेक्स्ट में पूरे डेटा का टोटल पास कर रहे हैं
        'total_ce_oi': total_ce_oi,
        'total_pe_oi': total_pe_oi,
        'total_ce_coi': total_ce_coi,
        'total_pe_coi': total_pe_coi,
        'is_search_dashboard': True,
    }

    if is_ajax:
        return render(request, 'mystock/table_partial.html', context)
    
    return render(request, 'mystock/search_dashboard.html', context)
@login_required
def trigger_expiry_update(request):
    # symbols_to_update = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX","RELIANCE"]
    
    # for symbol in symbols_to_update:
    update_instrument_store_bulk()
        
    return JsonResponse({"status": "success", "message": "Expiry dates updated successfully!"})

def _parse_expiry_param(expiry_str):
    """
    Expiry date string को datetime.date ऑब्जेक्ट में बदलता है।
    विभिन्न फॉर्मेट्स को सपोर्ट करता है:
    - '2026-11-23' (YYYY-MM-DD)
    - '23-Nov-2026' (d-b-Y)
    - '23-Nov' (d-b)
    - '23-November-2026' (d-B-Y)
    - '23-November' (d-B)
    - '23/11/2026' (d/m/Y)
    """
    if not expiry_str:
        return None
    expiry_str = str(expiry_str).strip()
    if not expiry_str:
        return None
    today = timezone.localdate()
    for fmt in ('%Y-%m-%d', '%d-%b-%Y', '%d-%b', '%d-%B-%Y', '%d-%B', '%d/%m/%Y', '%Y/%m/%d'):
        try:
            d_str = expiry_str
            if fmt in ('%d-%b', '%d-%B') and len(expiry_str.split('-')) == 2:
                d_str = f"{expiry_str}-{today.year}"
                fmt_to_use = '%d-%b-%Y' if fmt == '%d-%b' else '%d-%B-%Y'
            else:
                fmt_to_use = fmt
            return datetime.strptime(d_str, fmt_to_use).date()
        except Exception:
            continue
    return None

def specific_strike_oi_data(request):
    symbol = request.GET.get('symbol', 'NIFTY')
    strike_price = request.GET.get('strike')
    expiry_date = request.GET.get('expiry')

    if not strike_price:
        return JsonResponse({"error": "Strike required"}, status=400)

    ist = pytz.timezone('Asia/Kolkata')
    today = timezone.localdate()
    target_date = today
    day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
    day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)

    # 1. Base Query filter
    parsed_expiry = _parse_expiry_param(expiry_date)
    qs = OptionChain.objects.filter(
        Symbol=symbol,
        Strike_Price=strike_price,
        Time__gte=day_start,
        Time__lte=day_end
    )
    if parsed_expiry:
        qs_exp = qs.filter(Expiry_Date=parsed_expiry)
        if qs_exp.exists():
            qs = qs_exp

    # Weekend / Off-market fallback: अगर आज कोई डेटा नहीं मिला, तो अंतिम उपलब्ध तारीख का डेटा लें
    if not qs.exists():
        latest_entry = OptionChain.objects.filter(Symbol=symbol, Strike_Price=strike_price).order_by('-Time').first()
        if not latest_entry:
            latest_entry = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').first()
        if latest_entry and latest_entry.Time:
            target_date = timezone.localtime(latest_entry.Time, ist).date()
            day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
            day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)
            qs = OptionChain.objects.filter(
                Symbol=symbol,
                Strike_Price=strike_price,
                Time__gte=day_start,
                Time__lte=day_end
            )
            if parsed_expiry:
                qs_exp = qs.filter(Expiry_Date=parsed_expiry)
                if qs_exp.exists():
                    qs = qs_exp

    # 2. 9:15 से 15:30 तक 1 मिनट के फिक्स टाइम स्लॉट्स बनाना
    master_times = []
    current = datetime.combine(target_date, dt_time(9, 15))
    end_time = datetime.combine(target_date, dt_time(15, 30))
    
    while current <= end_time:
        master_times.append(current.strftime("%H:%M"))
        current += timedelta(minutes=1) # 1 मिनट का अंतराल

    db_data = list(qs.order_by('Time').values(
        'Time', 'CE_OI', 'PE_OI', 'CE_OI_percent', 'PE_OI_percent'
    ))

    if not db_data:
        return JsonResponse({"error": "No data found"}, status=404)

    # डेटा में उपलब्ध सबसे आखिरी समय (ताकि भविष्य को खाली रखा जा सके)
    latest_db_time = timezone.localtime(db_data[-1]['Time'], ist).strftime("%H:%M")

    # 3. डेटा को डिक्शनरी में मैप करना (Total OI के लिए सही CE_OI और PE_OI मैप करना)
    data_map = {}
    for entry in db_data:
        t_str = timezone.localtime(entry['Time'], ist).strftime("%H:%M")
        data_map[t_str] = {
            "ce_oi": entry['CE_OI'],
            "pe_oi": entry['PE_OI'],
            "ce_pct": entry['CE_OI_percent'],
            "pe_pct": entry['PE_OI_percent'],
        }

    # 4. Forward Fill Logic (पिछली वैल्यू भरना)
    ce_oi_list, pe_oi_list, ce_pct_list, pe_pct_list = [], [], [], []
    
    last_val = None # पिछली उपलब्ध वैल्यू स्टोर करने के लिए
    found_first_data = False

    for t in master_times:
        if t in data_map:
            # नया डेटा मिला, इसे सेव करें और लिस्ट में डालें
            last_val = data_map[t]
            found_first_data = True
            ce_oi_list.append(last_val["ce_oi"])
            pe_oi_list.append(last_val["pe_oi"])
            ce_pct_list.append(last_val["ce_pct"])
            pe_pct_list.append(last_val["pe_pct"])
        
        elif found_first_data and t <= latest_db_time:
            # बीच में डेटा गायब है, तो पिछली वैल्यू (Last Known) भरें
            ce_oi_list.append(last_val["ce_oi"])
            pe_oi_list.append(last_val["pe_oi"])
            ce_pct_list.append(last_val["ce_pct"])
            pe_pct_list.append(last_val["pe_pct"])
        
        else:
            # 9:15 से पहले या भविष्य के समय के लिए None भेजें
            ce_oi_list.append(None)
            pe_oi_list.append(None)
            ce_pct_list.append(None)
            pe_pct_list.append(None)

    return JsonResponse({
        "times": master_times,
        "ce_oi": ce_oi_list,
        "pe_oi": pe_oi_list,
        "ce_pct": ce_pct_list,
        "pe_pct": pe_pct_list,
    })
# 2. Page View (जो खाली HTML पेज खोलेगा)
@xframe_options_exempt
def render_chart_page(request):
    return render(request, 'mystock/oi_chart_js.html', {
        'symbol': request.GET.get('symbol'),
        'strike': request.GET.get('strike'),
        'expiry': request.GET.get('expiry', '')
    })

# 1. API View (जो सिर्फ डेटा देगा)
def specific_strike_coi_data(request):
    symbol = request.GET.get('symbol', 'NIFTY')
    strike_price = request.GET.get('strike')
    expiry_date = request.GET.get('expiry')

    if not strike_price:
        return JsonResponse({"error": "Strike required"}, status=400)

    ist = pytz.timezone('Asia/Kolkata')
    today = timezone.localdate()
    target_date = today
    day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
    day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)

    # 1. Base Query filter
    parsed_expiry = _parse_expiry_param(expiry_date)
    qs = OptionChain.objects.filter(
        Symbol=symbol,
        Strike_Price=strike_price,
        Time__gte=day_start,
        Time__lte=day_end
    )
    if parsed_expiry:
        qs_exp = qs.filter(Expiry_Date=parsed_expiry)
        if qs_exp.exists():
            qs = qs_exp

    # Weekend / Off-market fallback: अगर आज कोई डेटा नहीं मिला, तो अंतिम उपलब्ध तारीख का डेटा लें
    if not qs.exists():
        latest_entry = OptionChain.objects.filter(Symbol=symbol, Strike_Price=strike_price).order_by('-Time').first()
        if not latest_entry:
            latest_entry = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').first()
        if latest_entry and latest_entry.Time:
            target_date = timezone.localtime(latest_entry.Time, ist).date()
            day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
            day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)
            qs = OptionChain.objects.filter(
                Symbol=symbol,
                Strike_Price=strike_price,
                Time__gte=day_start,
                Time__lte=day_end
            )
            if parsed_expiry:
                qs_exp = qs.filter(Expiry_Date=parsed_expiry)
                if qs_exp.exists():
                    qs = qs_exp

    # 2. 9:15 से 15:30 तक 1 मिनट के फिक्स टाइम स्लॉट्स बनाना
    master_times = []
    current = datetime.combine(target_date, dt_time(9, 15))
    end_time = datetime.combine(target_date, dt_time(15, 30))
    
    while current <= end_time:
        master_times.append(current.strftime("%H:%M"))
        current += timedelta(minutes=1) # 1 मिनट का अंतराल

    db_data = list(qs.order_by('Time').values(
        'Time', 'CE_COI', 'PE_COI', 'CE_COI_percent', 'PE_COI_percent'
    ))

    if not db_data:
        return JsonResponse({"error": "No data found"}, status=404)

    # डेटा में उपलब्ध सबसे आखिरी समय (ताकि भविष्य को खाली रखा जा सके)
    latest_db_time = timezone.localtime(db_data[-1]['Time'], ist).strftime("%H:%M")

    # 3. डेटा को डिक्शनरी में मैप करना
    data_map = {}
    for entry in db_data:
        t_str = timezone.localtime(entry['Time'], ist).strftime("%H:%M")
        data_map[t_str] = {
            "ce_coi": entry['CE_COI'],
            "pe_coi": entry['PE_COI'],
            "ce_pct": entry['CE_COI_percent'],
            "pe_pct": entry['PE_COI_percent'],
        }

    # 4. Forward Fill Logic (पिछली वैल्यू भरना)
    ce_coi_list, pe_coi_list, ce_pct_list, pe_pct_list = [], [], [], []
    
    last_val = None # पिछली उपलब्ध वैल्यू स्टोर करने के लिए
    found_first_data = False

    for t in master_times:
        if t in data_map:
            # नया डेटा मिला, इसे सेव करें और लिस्ट में डालें
            last_val = data_map[t]
            found_first_data = True
            ce_coi_list.append(last_val["ce_coi"])
            pe_coi_list.append(last_val["pe_coi"])
            ce_pct_list.append(last_val["ce_pct"])
            pe_pct_list.append(last_val["pe_pct"])
        
        elif found_first_data and t <= latest_db_time:
            # बीच में डेटा गायब है, तो पिछली वैल्यू (Last Known) भरें
            ce_coi_list.append(last_val["ce_coi"])
            pe_coi_list.append(last_val["pe_coi"])
            ce_pct_list.append(last_val["ce_pct"])
            pe_pct_list.append(last_val["pe_pct"])
        
        else:
            # 9:15 से पहले या भविष्य के समय के लिए None भेजें
            ce_coi_list.append(None)
            pe_coi_list.append(None)
            ce_pct_list.append(None)
            pe_pct_list.append(None)

    return JsonResponse({
        "times": master_times,
        "ce_coi": ce_coi_list,
        "pe_coi": pe_coi_list,
        "ce_pct": ce_pct_list,
        "pe_pct": pe_pct_list,
    })

# 2. अपने चार्ट पेज वाले फंक्शन के ऊपर यह लाइन लिखें
@xframe_options_exempt
def render_chart_page_coi(request):
    return render(request, 'mystock/coi_chart_js.html', {
        'symbol': request.GET.get('symbol'),
        'strike': request.GET.get('strike'),
        'expiry': request.GET.get('expiry', '')
    })

# 1. API View (जो सिर्फ डेटा देगा)
def specific_strike_ltp_data(request):
    symbol = request.GET.get('symbol', 'NIFTY')
    strike_price = request.GET.get('strike')
    expiry_date = request.GET.get('expiry')

    if not strike_price:
        return JsonResponse({"error": "Strike required"}, status=400)

    ist = pytz.timezone('Asia/Kolkata')
    today = timezone.localdate()
    target_date = today
    day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
    day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)

    # 1. Base Query filter
    parsed_expiry = _parse_expiry_param(expiry_date)
    qs = OptionChain.objects.filter(
        Symbol=symbol,
        Strike_Price=strike_price,
        Time__gte=day_start,
        Time__lte=day_end
    )
    if parsed_expiry:
        qs_exp = qs.filter(Expiry_Date=parsed_expiry)
        if qs_exp.exists():
            qs = qs_exp

    # Weekend / Off-market fallback: अगर आज कोई डेटा नहीं मिला, तो अंतिम उपलब्ध तारीख का डेटा लें
    if not qs.exists():
        latest_entry = OptionChain.objects.filter(Symbol=symbol, Strike_Price=strike_price).order_by('-Time').first()
        if not latest_entry:
            latest_entry = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').first()
        if latest_entry and latest_entry.Time:
            target_date = timezone.localtime(latest_entry.Time, ist).date()
            day_start = timezone.make_aware(datetime.combine(target_date, dt_time.min), ist)
            day_end = timezone.make_aware(datetime.combine(target_date, dt_time.max), ist)
            qs = OptionChain.objects.filter(
                Symbol=symbol,
                Strike_Price=strike_price,
                Time__gte=day_start,
                Time__lte=day_end
            )
            if parsed_expiry:
                qs_exp = qs.filter(Expiry_Date=parsed_expiry)
                if qs_exp.exists():
                    qs = qs_exp

    # 2. 9:15 से 15:30 तक 1 मिनट के फिक्स टाइम स्लॉट्स बनाना
    master_times = []
    current = datetime.combine(target_date, dt_time(9, 15))
    end_time = datetime.combine(target_date, dt_time(15, 30))
    
    while current <= end_time:
        master_times.append(current.strftime("%H:%M"))
        current += timedelta(minutes=1) # 1 मिनट का अंतराल

    db_data = list(qs.order_by('Time').values(
        'Time', 'CE_LTP', 'PE_LTP', 'CE_CLTP', 'PE_CLTP'
    ))

    if not db_data:
        return JsonResponse({"error": "No data found"}, status=404)

    # डेटा में उपलब्ध सबसे आखिरी समय (ताकि भविष्य को खाली रखा जा सके)
    latest_db_time = timezone.localtime(db_data[-1]['Time'], ist).strftime("%H:%M")

    # 3. डेटा को डिक्शनरी में मैप करना
    data_map = {}
    for entry in db_data:
        t_str = timezone.localtime(entry['Time'], ist).strftime("%H:%M")
        data_map[t_str] = {
            "ce_ltp": entry['CE_LTP'],
            "pe_ltp": entry['PE_LTP'],
            "ce_cltp": entry['CE_CLTP'],
            "pe_cltp": entry['PE_CLTP'],
        }

    # 4. Forward Fill Logic (पिछली वैल्यू भरना)
    ce_ltp_list, pe_ltp_list, ce_cltp_list, pe_cltp_list = [], [], [], []
    
    last_val = None # पिछली उपलब्ध वैल्यू स्टोर करने के लिए
    found_first_data = False

    for t in master_times:
        if t in data_map:
            # नया डेटा मिला, इसे सेव करें और लिस्ट में डालें
            last_val = data_map[t]
            found_first_data = True
            ce_ltp_list.append(last_val["ce_ltp"])
            pe_ltp_list.append(last_val["pe_ltp"])
            ce_cltp_list.append(last_val["ce_cltp"])
            pe_cltp_list.append(last_val["pe_cltp"])
        
        elif found_first_data and t <= latest_db_time:
            # बीच में डेटा गायब है, तो पिछली वैल्यू (Last Known) भरें
            ce_ltp_list.append(last_val["ce_ltp"])
            pe_ltp_list.append(last_val["pe_ltp"])
            ce_cltp_list.append(last_val["ce_cltp"])
            pe_cltp_list.append(last_val["pe_cltp"])
        
        else:
            # 9:15 से पहले या भविष्य के समय के लिए None भेजें
            ce_ltp_list.append(None)
            pe_ltp_list.append(None)
            ce_cltp_list.append(None)
            pe_cltp_list.append(None)

    return JsonResponse({
        "times": master_times,
        "ce_ltp": ce_ltp_list,
        "pe_ltp": pe_ltp_list,
        "ce_cltp": ce_cltp_list,
        "pe_cltp": pe_cltp_list,
    })

# 2. अपने चार्ट पेज वाले फंक्शन के ऊपर यह लाइन लिखें
@xframe_options_exempt
def render_chart_page_ltp(request):
    symbol = request.GET.get('symbol', 'NIFTY')
    strike = request.GET.get('strike')
    r_strike = 0
    s_strike = 0
    try:
        from .trade_logic import get_master_levels
        from django.utils import timezone
        today = timezone.now().date()
        ml = get_master_levels(symbol, today, use_cache=True)
        if ml:
            r_strike = float(ml.get('R', {}).get('strike') or 0)
            s_strike = float(ml.get('S', {}).get('strike') or 0)
    except Exception:
        pass

    return render(request, 'mystock/ltp_chart_js.html', {
        'symbol': symbol,
        'strike': strike,
        'r_strike': r_strike,
        's_strike': s_strike,
    })





# ─────────────────────────────────────────────
# Helper: Symbol → instrument_key (DB से)
# ─────────────────────────────────────────────
def get_instrument_key(symbol: str):
    """
    InstrumentStore से symbol के basis पर instrument_key लौटाता है।
    symbol case-insensitive match होता है।
    नहीं मिला तो None return करता है।
    """
    try:
        obj = InstrumentStore.objects.get(symbol__iexact=symbol.strip())
        return obj.instrument_key
    except InstrumentStore.DoesNotExist:
        return None



# ─────────────────────────────────────────────
# Helper: OptionChain से Reversal lines fetch
# सिर्फ Support–Resistance के बीच की strikes
# ─────────────────────────────────────────────
def get_reversal_lines(symbol: str, from_date: str, to_date: str):
    from datetime import date as _date
    today_str = _date.today().isoformat()
    cache_key = f"final_rev_lines_v4_{symbol}_{from_date}_{to_date}"

    cached_lines = cache.get(cache_key)
    if cached_lines is not None:
        return cached_lines

    try:
        step = 100 if 'BANKNIFTY' in symbol or 'SENSEX' in symbol else 50
        def valid(v): return v is not None and not math.isnan(float(v)) and not math.isinf(float(v))

        day_start = timezone.make_aware(datetime.combine(
            datetime.strptime(from_date, '%Y-%m-%d').date(), dt_time.min))
        day_end   = timezone.make_aware(datetime.combine(
            datetime.strptime(to_date,   '%Y-%m-%d').date(), dt_time.max))

        # =======================================================
        # 1. 🟢 मास्टर S/R स्ट्राइक निकालना (trade_logic Cache / DB से)
        # =======================================================
        master_levels = get_master_levels(symbol, day_start.date(), use_cache=True)
        if not master_levels:
            return []

        # ✅ FIX 1: eff_res_strike और eff_sup_strike सिर्फ master_levels से लो
        eff_res_strike = float(master_levels.get("R", {}).get("strike") or 0)
        eff_sup_strike = float(master_levels.get("S", {}).get("strike") or 0)

        # ✅ Reversal values भी master_levels से लो
        current_res_val = float(master_levels.get("R", {}).get("entry") or 0)
        current_sup_val = float(master_levels.get("S", {}).get("entry") or 0)

        if not eff_res_strike and not eff_sup_strike and not current_res_val and not current_sup_val:
            return []

        # DB query range: effective strikes के आसपास की सभी strikes
        valid_strikes = [s for s in (eff_sup_strike, eff_res_strike) if s > 0]
        if valid_strikes:
            global_low  = min(valid_strikes) - step
            global_high = max(valid_strikes) + step
        else:
            global_low  = 0
            global_high = 0

        # =======================================================
        # 2. 🟢 आसपास की strikes की Latest Reversal Value निकालना
        #    (secondary CE/PE lines के लिए)
        # =======================================================
        strike_history = {}
        spot_price = None

        if from_date == today_str:
            # 🚀 Redis से पढ़ें (0 DB Query)
            history_key = f"moving_history_all_{symbol.upper()}"
            redis_data = cache.get(history_key)
            if redis_data:
                for k, v in redis_data.items():
                    try:
                        s = float(k)
                        if global_low <= s <= global_high:
                            # Redis में ce_hist/pe_hist का last value ही latest है
                            ce_hist = v.get('ce_hist', [])
                            pe_hist = v.get('pe_hist', [])

                            # 🛡️ FIX: Redis से आए float को Infinity/NaN से बचाएं
                            def _safe(val):
                                try:
                                    f = float(val)
                                    return f if math.isfinite(f) else None
                                except (TypeError, ValueError):
                                    return None

                            strike_history[s] = {
                                'latest_ce': _safe(ce_hist[-1]['value']) if ce_hist else _safe(v.get('latest_ce')),
                                'latest_pe': _safe(pe_hist[-1]['value']) if pe_hist else _safe(v.get('latest_pe')),
                            }
                    except (ValueError, TypeError, KeyError):
                        continue
                spot_price = cache.get(f'live_nifty_spot_{symbol.upper()}') or 0

        # अगर Redis खाली है या पुरानी डेट है → Database से लें
        if not strike_history:
            oc_qs = OptionChain.objects.filter(
                Symbol=symbol, Time__gte=day_start, Time__lte=day_end,
                Strike_Price__gte=global_low, Strike_Price__lte=global_high
            ).values('Strike_Price', 'Spot_Price', 'Reversl_Ce', 'Reversl_Pe').order_by('Time')

            for row in oc_qs:
                s = float(row['Strike_Price'])
                if s not in strike_history:
                    strike_history[s] = {'latest_ce': None, 'latest_pe': None}

                if row.get('Spot_Price'):
                    spot_price = float(row['Spot_Price'])

                rev_ce = row.get('Reversl_Ce')
                if valid(rev_ce):
                    strike_history[s]['latest_ce'] = float(rev_ce)

                rev_pe = row.get('Reversl_Pe')
                if valid(rev_pe):
                    strike_history[s]['latest_pe'] = float(rev_pe)

        # =======================================================
        # 3. 🎨 फाइनल लाइनें जनरेट करना
        # =======================================================
        lines = []
        seen_ce, seen_pe = set(), set()

        # ✅ मुख्य R लाइन — master_levels का सही entry value
        if current_res_val > 0:
            lines.append({
                "price": current_res_val,
                "strike": eff_res_strike,
                "type": "CE",
                "color": "#ff8c00",
                "width": 4,
                "dash": 0,
                "label": f"R {eff_res_strike:.0f}",
            })
            seen_ce.add(current_res_val)

        # ✅ मुख्य S लाइन — master_levels का सही entry value
        if current_sup_val > 0:
            lines.append({
                "price": current_sup_val,
                "strike": eff_sup_strike,
                "type": "PE",
                "color": "#00bfff",
                "width": 4,
                "dash": 0,
                "label": f"S {eff_sup_strike:.0f}",
            })
            seen_pe.add(current_sup_val)

        # Secondary CE/PE lines (spot के आसपास की बाकी strikes)
        for strike, data in sorted(strike_history.items()):
            if not spot_price:
                continue
            is_top    = (strike == eff_res_strike)
            is_bottom = (strike == eff_sup_strike)

            latest_ce = data.get('latest_ce')
            if latest_ce is not None and latest_ce not in seen_ce:
                if latest_ce >= spot_price or is_top:
                    seen_ce.add(latest_ce)
                    lines.append({
                        "price": latest_ce,
                        "strike": float(strike),
                        "type": "CE",
                        "color": "#f85149",
                        "width": 1,
                        "dash": 0,
                        "label": f"CE {strike:.0f}",
                    })

            latest_pe = data.get('latest_pe')
            if latest_pe is not None and latest_pe not in seen_pe:
                if latest_pe < spot_price or is_bottom:
                    seen_pe.add(latest_pe)
                    lines.append({
                        "price": latest_pe,
                        "strike": float(strike),
                        "type": "PE",
                        "color": "#3fb950",
                        "width": 1,
                        "dash": 0,
                        "label": f"P {strike:.0f}",
                    })

        lines.sort(key=lambda x: x["price"], reverse=True)

        # 🛡️ FIX: Cache में store करने और return करने से पहले Infinity/NaN साफ़ करें
        lines = sanitize_json_data(lines)

        timeout = 15 if from_date == today_str else 86400  # 🔴 Live: 15s cache ताकि जल्दी update हो
        cache.set(cache_key, lines, timeout=timeout)

        return lines

    except Exception as e:
        import traceback
        print(f"Reversal lines error: {e}")
        traceback.print_exc()
        return []

# ─────────────────────────────────────────────
# View: Live Reversal Lines Only API
# (Dashboard Chart के live update के लिए)
# ─────────────────────────────────────────────
@login_required
def reversal_lines_api(request):
    """
    सिर्फ Reversal Lines return करता है — candle data नहीं।
    Dashboard Chart इसे हर WebSocket update पर poll करेगा।
    Cache timeout: 15 seconds (ताकि नया S/R मिलते ही lines update हों)

    Query Params:
        symbol    : NIFTY / BANKNIFTY etc.
        from_date : YYYY-MM-DD
        to_date   : YYYY-MM-DD
    """
    from datetime import date as _date
    today_str = _date.today().isoformat()

    symbol    = request.GET.get("symbol",    "NIFTY").strip().upper()
    from_date = request.GET.get("from_date", today_str)
    to_date   = request.GET.get("to_date",   today_str)

    # Live reversal lines fetch करें (get_reversal_lines internally cache करता है)
    lines = get_reversal_lines(symbol, from_date, to_date)
    master_levels = get_master_levels(symbol, from_date, use_cache=True)

    # एक simple hash बनाएं ताकि frontend detect कर सके कि कुछ बदला या नहीं
    import hashlib, json
    lines_hash = hashlib.md5(json.dumps(lines, sort_keys=True, default=str).encode()).hexdigest()[:8]

    return JsonResponse({
        "symbol":         symbol,
        "from_date":      from_date,
        "to_date":        to_date,
        "lines_hash":     lines_hash,
        "reversal_lines": lines,
        "master_levels":  master_levels,
    })

# ─────────────────────────────────────────────
# Helper: Upstox API से candle data fetch
# ─────────────────────────────────────────────
def fetch_candle_data(instrument_key: str, unit: str, interval: str, to_date: str, from_date: str):
    """
    आज की date है  → Intraday endpoint (date params नहीं चाहिए)
    पुरानी date है → Historical endpoint (from/to date जरूरी)
    """
    encoded_key = requests.utils.quote(instrument_key, safe='')
    today_str   = date.today().isoformat()

    if from_date == today_str:
        # ── Intraday (live today's data) ──
        url = (
            f"https://api.upstox.com/v3/historical-candle/intraday/"
            f"{encoded_key}/{unit}/{interval}"
        )
    else:
        # ── Historical (past dates) ──
        url = (
            f"https://api.upstox.com/v3/historical-candle/"
            f"{encoded_key}/{unit}/{interval}/{to_date}/{from_date}"
        )

    headers = {
        "Content-Type": "application/json",
        "Accept":        "application/json",
        "Authorization": f"Bearer {access_token}",
    }

    try:
        response = requests.get(url, headers=headers, timeout=(3.0, 6.0))
        if response.status_code == 200:
            return {"success": True, "data": response.json()}
        elif response.status_code == 404:
            # 🟢 FIX: 404 means no completed candles generated yet for this intraday range (e.g. before 09:16 AM)
            return {"success": True, "data": {"data": {"candles": []}}}
        else:
            return {"success": False, "error": f"API Error {response.status_code}: {response.text}"}
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": f"Connection Error: {str(e)}"}


# ─────────────────────────────────────────────
# Helper: Raw candles parse करना
# ─────────────────────────────────────────────
def parse_candles(api_response: dict):
    """
    Upstox v3 response से candle list बनाता है।
    Format: [timestamp, open, high, low, close, volume, oi]
    """
    raw = api_response.get("data", {}).get("candles", [])
    candles = []
    for c in raw:
        candles.append({
            "time":   c[0],
            "open":   c[1],
            "high":   c[2],
            "low":    c[3],
            "close":  c[4],
            "volume": c[5],
            "oi":     c[6] if len(c) > 6 else 0,
        })
    candles.reverse()
    return candles


def _parse_before_dt(before_raw, ist_tz):
    """Parse a `before` query param (Unix sec/ms or ISO string) into an IST-aware datetime."""
    if before_raw is None:
        return None
    raw = str(before_raw).strip()
    if not raw:
        return None
    try:
        ts = float(raw)
        if ts <= 0 or math.isnan(ts) or math.isinf(ts):
            return None
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=ist_tz)
    except (ValueError, TypeError, OverflowError, OSError):
        pass

    try:
        iso_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            return ist_tz.localize(dt)
        return dt.astimezone(ist_tz)
    except ValueError:
        return None


def _parse_candle_dt(time_val, ist_tz):
    """Parse a candle `time` value into an IST-aware datetime."""
    if not time_val:
        return None
    if isinstance(time_val, (int, float)):
        ts = float(time_val)
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=ist_tz)
    s = str(time_val).strip()
    if not s:
        return None
    try:
        iso_str = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            return ist_tz.localize(dt)
        return dt.astimezone(ist_tz)
    except ValueError:
        return None


def _fetch_candles_before(instrument_key: str, unit: str, interval: str, before_dt: datetime, ist_tz, cache_prefix: str):
    """
    Fetch older candles strictly before `before_dt` for backward infinite scroll.
    Combines earlier intraday candles (if applicable) and historical date chunks.
    """
    now_ist = datetime.now(ist_tz)
    today_dt = now_ist.date()
    today_str = today_dt.isoformat()

    collected = []
    source = "upstox"
    last_error = None

    if before_dt.date() >= today_dt and before_dt.time() > dt_time(9, 15) and now_ist.time() >= dt_time(9, 16):
        res_intra = fetch_candle_data(instrument_key, unit, interval, today_str, today_str)
        if res_intra.get("success"):
            for c in parse_candles(res_intra.get("data", {})):
                c_dt = _parse_candle_dt(c.get("time"), ist_tz)
                if c_dt and c_dt < before_dt:
                    collected.append((c_dt, c))
        else:
            last_error = res_intra.get("error")

    if len(collected) < 20:
        if before_dt.date() >= today_dt:
            cursor_to = today_dt - timedelta(days=1)
        elif before_dt.time() <= dt_time(9, 15):
            cursor_to = before_dt.date() - timedelta(days=1)
        else:
            cursor_to = before_dt.date()

        if cursor_to >= today_dt:
            cursor_to = today_dt - timedelta(days=1)

        is_minutes = (unit == "minutes")
        chunk_spans = (4, 14) if (is_minutes and str(interval) == "1") else ((7, 14) if is_minutes else (90, 180))

        for span_days in chunk_spans:
            chunk_from = cursor_to - timedelta(days=span_days - 1)
            from_str = chunk_from.isoformat()
            to_str = cursor_to.isoformat()
            chunk_cache_key = f"{cache_prefix}_{unit}_{interval}_{from_str}_{to_str}"

            chunk_candles = cache.get(chunk_cache_key)
            if chunk_candles is not None:
                source = "upstox_cache"
            else:
                res_hist = fetch_candle_data(instrument_key, unit, interval, to_str, from_str)
                if not res_hist.get("success"):
                    last_error = res_hist.get("error")
                    break
                chunk_candles = parse_candles(res_hist.get("data", {}))
                if chunk_candles:
                    cache.set(chunk_cache_key, chunk_candles, timeout=86400)

            added_in_chunk = 0
            for c in chunk_candles:
                c_dt = _parse_candle_dt(c.get("time"), ist_tz)
                if c_dt and c_dt < before_dt:
                    collected.append((c_dt, c))
                    added_in_chunk += 1

            if added_in_chunk > 0:
                break
            cursor_to = chunk_from - timedelta(days=1)

    if not collected and last_error:
        return {"success": False, "error": last_error, "candles": [], "has_more": False, "source": "error"}

    collected.sort(key=lambda item: item[0])
    deduped = []
    seen_times = set()
    for c_dt, c in collected:
        ts_key = int(c_dt.timestamp())
        if ts_key not in seen_times:
            seen_times.add(ts_key)
            deduped.append(c)

    return {
        "success": True,
        "candles": deduped,
        "has_more": len(deduped) > 0,
        "source": source,
    }


def get_prev_day_close(symbol: str, instrument_key: str, ref_date_str: str = None, ist_tz=None):
    """
    पिछले ट्रेडिंग दिन का आधिकारिक क्लोज प्राइस लाता है (12h कैश के साथ)।
    1) Upstox daily historical candle (last trading day < ref_date)
    2) Fallback: OptionChain DB का पिछला रिकॉर्ड
    """
    if ist_tz is None:
        ist_tz = pytz.timezone('Asia/Kolkata')
    try:
        ref_dt = date.fromisoformat(str(ref_date_str).strip()) if ref_date_str else datetime.now(ist_tz).date()
    except ValueError:
        ref_dt = datetime.now(ist_tz).date()

    cache_key = f"prev_day_close_{symbol}_{ref_dt.isoformat()}"
    cached_val = cache.get(cache_key)
    if cached_val is not None:
        try:
            v = float(cached_val)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass

    prev_close = None
    try:
        to_str = (ref_dt - timedelta(days=1)).isoformat()
        from_str = (ref_dt - timedelta(days=10)).isoformat()
        res = fetch_candle_data(instrument_key, "days", "1", to_str, from_str)
        if res.get("success"):
            daily = parse_candles(res.get("data", {}))
            older_daily = []
            for c in daily:
                c_dt = _parse_candle_dt(c.get("time"), ist_tz)
                if c_dt and c_dt.date() < ref_dt and c.get("close") is not None:
                    older_daily.append((c_dt, float(c["close"])))
            if older_daily:
                older_daily.sort(key=lambda item: item[0])
                val = older_daily[-1][1]
                if val > 0:
                    prev_close = val
    except Exception:
        pass

    if not prev_close:
        try:
            sp = (
                OptionChain.objects.filter(Symbol=symbol, Time__date__lt=ref_dt)
                .order_by('-Time')
                .values_list('Spot_Price', flat=True)
                .first()
            )
            if sp is not None and float(sp) > 0:
                prev_close = float(sp)
        except Exception:
            pass

    if prev_close and prev_close > 0:
        cache.set(cache_key, prev_close, timeout=43200)
        return prev_close
    return None


def _attach_prev_close_metrics(resp_dict: dict, symbol: str, instrument_key: str, ref_date_str: str, live_spot, ist_tz):
    """Attach `prev_close`, `change`, and `pChange` to candle_api JSON responses."""
    prev_close = resp_dict.get("prev_close")
    if not prev_close:
        prev_close = get_prev_day_close(symbol, instrument_key, ref_date_str, ist_tz=ist_tz)

    candles = resp_dict.get("candles") or []
    latest_price = None
    if candles:
        try:
            latest_price = float(candles[-1]["close"])
        except (TypeError, ValueError, KeyError):
            latest_price = None
    if latest_price is None and live_spot:
        try:
            latest_price = float(live_spot)
        except (TypeError, ValueError):
            latest_price = None

    change = None
    p_change = None
    if prev_close and prev_close > 0 and latest_price and latest_price > 0:
        change = round(latest_price - prev_close, 2)
        p_change = round((change / prev_close) * 100.0, 2)

    resp_dict["prev_close"] = round(prev_close, 2) if prev_close else None
    resp_dict["change"] = change
    resp_dict["pChange"] = p_change
    return resp_dict

# ─────────────────────────────────────────────
# View 1: Chart Page (HTML render)
# ─────────────────────────────────────────────
@login_required
@xframe_options_exempt
def chart_view(request):
    # आज की तारीख (YYYY-MM-DD फॉर्मेट में)
    today_str = date.today().isoformat()

    symbol    = request.GET.get("symbol", "NIFTY").strip().upper()
    unit      = request.GET.get("unit", "minutes")
    interval  = request.GET.get("interval", "5")
    
    # अगर URL में डेट नहीं है, तो आज की डेट (today_str) का उपयोग करें
    from_date = request.GET.get("from_date", today_str)
    to_date   = request.GET.get("to_date", today_str)
    
    context = {
        "symbol":         symbol,
        "unit":           unit,
        "interval":       interval,
        "from_date":      from_date,
        "to_date":        to_date,
    }
    return render(request, "mystock/chart.html", context)

# ─────────────────────────────────────────────
# View 2: AJAX JSON API endpoint
# ─────────────────────────────────────────────
def candle_api(request):
    IST_tz    = pytz.timezone('Asia/Kolkata')
    now_ist   = datetime.now(IST_tz)
    today_str = now_ist.date().isoformat()

    symbol    = request.GET.get("symbol",    "").strip().upper()
    unit      = request.GET.get("unit",      "minutes")
    interval  = request.GET.get("interval",  "5")
    from_date = request.GET.get("from_date", today_str)
    to_date   = request.GET.get("to_date",   today_str)
    before_raw = request.GET.get("before", "").strip()
    show_reversal = request.GET.get("reversal", "1") != "0"

    if not symbol:
        return JsonResponse({"error": "symbol parameter जरूरी है।"}, status=400)

    instrument_key = get_instrument_key(symbol)
    if not instrument_key:
        return JsonResponse({"error": f"'{symbol}' symbol DB में नहीं मिला।"}, status=404)

    if before_raw:
        before_dt = _parse_before_dt(before_raw, IST_tz)
        if not before_dt:
            return JsonResponse({"error": "Invalid before timestamp"}, status=400)
        res = _fetch_candles_before(
            instrument_key=instrument_key,
            unit=unit,
            interval=interval,
            before_dt=before_dt,
            ist_tz=IST_tz,
            cache_prefix=f"upstox_chart_{symbol}",
        )
        if not res.get("success"):
            return JsonResponse({
                "error": res.get("error", "Upstox API se candle data prapt nahi hua."),
                "candles": [],
                "count": 0,
                "has_more": False,
                "can_retry": True,
                "symbol": symbol,
            }, status=400)
        candles = res["candles"]
        return JsonResponse(sanitize_json_data({
            "status": "ok",
            "source": res.get("source", "upstox"),
            "symbol": symbol,
            "instrument_key": instrument_key,
            "interval": interval,
            "unit": unit,
            "before": before_raw,
            "count": len(candles),
            "candles": candles,
            "has_more": res.get("has_more", False),
        }))

    # 🟢 Latest Live Spot Price प्राप्त करें (Cache या OptionChain से)
    live_spot = cache.get(f'live_nifty_spot_{symbol}')
    if not live_spot:
        try:
            sp = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').values_list('Spot_Price', flat=True).first()
            if sp is not None:
                live_spot = float(sp)
        except Exception:
            live_spot = None

    is_today = (from_date == today_str)

    # 🟢 PRE-MARKET & OPENING GUARD (09:00 - 09:16 AM IST):
    # Upstox API के पास 09:16:00 से पहले आज की पहली intraday कैंडल नहीं होती।
    # इसलिए 09:16 से पहले Upstox पर अनपेक्षित रिक्वेस्ट न भेजें, सीधे खाली कैंडल्स + लाइव स्पॉट भेजें।
    if is_today and now_ist.time() < dt_time(9, 16):
        reversal_lines = get_reversal_lines(symbol, from_date, to_date) if show_reversal else []
        master_levels  = get_master_levels(symbol, from_date, use_cache=True) if show_reversal else {}
        response_data = {
            "symbol":         symbol,
            "instrument_key": instrument_key,
            "interval":       interval,
            "unit":           unit,
            "from_date":      from_date,
            "to_date":        to_date,
            "count":          0,
            "candles":        [],
            "reversal_lines": reversal_lines,
            "master_levels":  master_levels,
            "spot_price":     live_spot,
            "pre_market":     now_ist.time() < dt_time(9, 15),
            "market_opening": now_ist.time() >= dt_time(9, 15) and now_ist.time() < dt_time(9, 16),
            "first_candle_time": "09:16:00",
            "message":        "Pre-market / Market opening. First candle available at 09:16 AM."
        }
        _attach_prev_close_metrics(response_data, symbol, instrument_key, to_date, live_spot, IST_tz)
        return JsonResponse(sanitize_json_data(response_data))

    cache_key = f"upstox_chart_{symbol}_{unit}_{interval}_{from_date}_{to_date}"

    cached_data = cache.get(cache_key)
    if cached_data:
        cached_data = dict(cached_data)
        if show_reversal:
            cached_data["reversal_lines"] = get_reversal_lines(symbol, from_date, to_date)
            cached_data["master_levels"]  = get_master_levels(symbol, from_date, use_cache=True)
        else:
            cached_data["reversal_lines"] = []  # reversal=0 → खाली lines
            cached_data["master_levels"]  = {}
        cached_data["spot_price"] = live_spot
        _attach_prev_close_metrics(cached_data, symbol, instrument_key, to_date, live_spot, IST_tz)
        print(f"⚡ FAST CHART: {symbol} ({interval}m) served from CACHE 🚀")
        return JsonResponse(sanitize_json_data(cached_data))

    print(f"🔴 MISS: {symbol} ({interval}m) Fetching from UPSTOX 🌐")

    result = fetch_candle_data(instrument_key, unit, interval, to_date, from_date)
    if not result.get("success"):
        err_msg = result.get("error", "Upstox API se candle data prapt nahi hua.")
        print(f"⚠️ UPSTOX API ERROR [{symbol}]: {err_msg} - Database hit bypassed.")
        return JsonResponse({
            "error": err_msg,
            "candles": [],
            "count": 0,
            "can_retry": True,
            "symbol": symbol,
            "spot_price": live_spot,
        }, status=400)

    candles = parse_candles(result.get("data", []))
    reversal_lines = get_reversal_lines(symbol, from_date, to_date) if show_reversal else []
    master_levels  = get_master_levels(symbol, from_date, use_cache=True) if show_reversal else {}

    response_data = {
        "symbol":         symbol,
        "instrument_key": instrument_key,
        "interval":       interval,
        "unit":           unit,
        "from_date":      from_date,
        "to_date":        to_date,
        "count":          len(candles),
        "candles":        candles,
        "reversal_lines": reversal_lines,
        "master_levels":  master_levels,
        "spot_price":     live_spot,
    }

    # 🟢 BACKEND FIX: JSON में भेजने से पहले Infinity को साफ़ करें
    _attach_prev_close_metrics(response_data, symbol, instrument_key, to_date, live_spot, IST_tz)
    response_data = sanitize_json_data(response_data)

    candles_only = {k: v for k, v in response_data.items() if k not in ("reversal_lines", "master_levels", "change", "pChange")}

    # ✅ FIX: Empty candles को cache मत करो
    if len(candles) == 0:
        print(f"⚠️ SKIP CACHE: {symbol} — candles empty, not caching.")
        return JsonResponse(response_data)

    if from_date == today_str:
        current_time = datetime.now().time()
        market_open_time = dt_time(9, 15)   # ✅ NEW: Market open time
        market_end_time  = dt_time(15, 30)

        if current_time < market_open_time:
            # ✅ Pre-market: बहुत कम cache (जल्दी refresh होगा)
            cache_timeout = 30
            time_msg = "30 seconds (Pre-Market)"

        elif current_time > market_end_time:
            cache_timeout = 28800
            time_msg = "8 hours (Market Closed)"

        else:
            # ✅ Live Market: 30s cache — refresh interval से आधा रखो
            cache_timeout = 50
            time_msg = "50 seconds (Live Market)"

        cache.set(cache_key, candles_only, timeout=cache_timeout)
        print(f"✅ CACHED: {symbol} ({interval}m) for {time_msg}.")
    else:
        cache.set(cache_key, candles_only, timeout=86400)
        print(f"✅ CACHED: {symbol} ({interval}m) Historical for 24h.")

    return JsonResponse(response_data)


# ─────────────────────────────────────────────
# View 2B: Option Contract Candle API (Upstox API + DB Fallback)
# ─────────────────────────────────────────────
def option_candle_api(request):
    """
    Upstox API से Option Contract (CE / PE) का 1-minute या 5-minute Intraday Candlestick डेटा लाता है।
    अगर Upstox API से नहीं मिलता तो OptionChain DB से fallback करता है।
    """
    today_dt = date.today()
    today_str = today_dt.isoformat()
    symbol = request.GET.get("symbol", "NIFTY").strip().upper()
    strike = request.GET.get("strike", "").strip()
    opt_type = request.GET.get("opt_type", "PE").strip().upper()
    unit = request.GET.get("unit", "minutes")
    interval = request.GET.get("interval", "1")
    expiry = request.GET.get("expiry")
    from_date = request.GET.get("from_date", today_str)
    to_date = request.GET.get("to_date", today_str)
    before_raw = request.GET.get("before", "").strip()

    if not strike:
        return JsonResponse({"error": "strike parameter required"}, status=400)

    try:
        strike_float = float(strike)
        strike_key = str(strike_float)
    except ValueError:
        return JsonResponse({"error": "Invalid strike"}, status=400)

    before_dt = None
    if before_raw:
        IST_tz = pytz.timezone('Asia/Kolkata')
        before_dt = _parse_before_dt(before_raw, IST_tz)
        if not before_dt:
            return JsonResponse({"error": "Invalid before timestamp"}, status=400)

    # 🚀 FAST CACHE CHECK: अगर कैंडल्स पहले से कैश में हैं तो तुरंत लौटाएं (0 DB Calls)
    if not before_dt:
        fast_cache_key = f"opt_candle_cache_{symbol}_{opt_type}_{strike_float}_{interval}_{expiry or from_date}"
        fast_cached = cache.get(fast_cache_key)
        if fast_cached:
            if isinstance(fast_cached, dict) and "candles" in fast_cached:
                cached_source = fast_cached.get("source", "db_fallback")
                cached_candles = fast_cached.get("candles", [])
            else:
                cached_source = "upstox_cache"
                cached_candles = fast_cached
            return JsonResponse({
                "status": "ok",
                "source": cached_source,
                "symbol": symbol,
                "strike": strike_float,
                "opt_type": opt_type,
                "candles": cached_candles,
                "count": len(cached_candles)
            })

    # 1. InstrumentStore से option instrument_key ढूंढना
    instrument_key = None
    try:
        inst = InstrumentStore.objects.filter(symbol__iexact=symbol).first()
        if inst and inst.option_keys:
            # Candidate expiries की प्राथमिकता सूची तैयार करें (Active / Future Expiry पहले)
            candidate_expiries = []
            if expiry:
                exp_clean = str(expiry).strip()
                if exp_clean in inst.option_keys:
                    candidate_expiries.append(exp_clean)
                else:
                    exp_with_yr = f"{exp_clean}-{today_dt.year}" if "-" in exp_clean and len(exp_clean.split("-")) == 2 else exp_clean
                    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%b"):
                        try:
                            dt = datetime.strptime(exp_with_yr, fmt)
                            fmt_iso = dt.strftime("%Y-%m-%d")
                            if fmt_iso in inst.option_keys:
                                candidate_expiries.append(fmt_iso)
                                break
                        except Exception:
                            pass

            # OptionChain से वर्तमान सक्रिय expiry
            active_exp = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').values_list('Expiry_Date', flat=True).first()
            if active_exp:
                candidate_expiries.append(str(active_exp))

            # आज या भविष्य की expiries
            candidate_expiries.extend([e for e in sorted(inst.option_keys.keys()) if str(e) >= today_str])
            # हाल की पिछली expiries (reverse sorted)
            candidate_expiries.extend(sorted(inst.option_keys.keys(), reverse=True))

            # Strike key के सभी संभावित प्रारूप (उदा. '25250.0', '25250', '25250.00')
            candidate_strikes = [
                str(strike_float),
                f"{strike_float:.1f}",
                str(int(strike_float)) if strike_float.is_integer() else str(strike_float),
                f"{strike_float:.2f}",
            ]

            # Duplicates हटाएं और खोजें
            seen_exp = set()
            for exp_k in candidate_expiries:
                if exp_k in seen_exp:
                    continue
                seen_exp.add(exp_k)
                exp_data = inst.option_keys.get(exp_k, {})
                for s_k in candidate_strikes:
                    if s_k in exp_data:
                        instrument_key = exp_data[s_k].get(opt_type)
                        if instrument_key:
                            break
                if instrument_key:
                    break
    except Exception as e:
        print(f"Error finding option instrument key: {e}")

    # 2. अगर समय 09:16 के बाद है तो Upstox API से fetch करना
    IST_tz = pytz.timezone('Asia/Kolkata')
    now_ist = datetime.now(IST_tz)
    is_today = (from_date == today_str)
    is_before_916 = (not before_dt) and is_today and (now_ist.time() < dt_time(9, 16))

    # 🟢 PRE-MARKET GUARD (09:00 - 09:16 AM IST):
    # Upstox API के पास 09:16:00 से पहले आज की पहली intraday कैंडल नहीं होती।
    # स्पॉट चार्ट (candle_api) की तरह यहाँ भी 09:16 से पहले खाली कैंडल्स + pre_market स्टेटस भेजें ताकि पिछले दिन का DB डेटा लोड न हो
    if is_before_916:
        is_pre = (now_ist.time() < dt_time(9, 15))
        return JsonResponse({
            "status": "ok",
            "source": "pre_market" if is_pre else "market_opening",
            "symbol": symbol,
            "strike": strike_float,
            "opt_type": opt_type,
            "instrument_key": instrument_key,
            "candles": [],
            "count": 0,
            "pre_market": is_pre,
            "market_opening": not is_pre,
            "first_candle_time": "09:16:00",
            "message": "Pre-market. Market opens at 09:15 AM." if is_pre else "Market open. Building 1st live candle from cache ticks..."
        })

    if not instrument_key:
        return JsonResponse({
            "status": "error",
            "error": f"Instrument key not found for {symbol} {strike_float} {opt_type}",
            "candles": [],
            "count": 0,
            "can_retry": False
        }, status=404)

    if before_dt:
        res = _fetch_candles_before(
            instrument_key=instrument_key,
            unit=unit,
            interval=interval,
            before_dt=before_dt,
            ist_tz=IST_tz,
            cache_prefix=f"upstox_opt_candle_{instrument_key}",
        )
        if not res.get("success"):
            return JsonResponse({
                "status": "error",
                "error": res.get("error", "Upstox API option candle fetch failed"),
                "candles": [],
                "count": 0,
                "has_more": False,
                "can_retry": True,
            }, status=400)
        candles = res["candles"]
        return JsonResponse(sanitize_json_data({
            "status": "ok",
            "source": res.get("source", "upstox"),
            "symbol": symbol,
            "strike": strike_float,
            "opt_type": opt_type,
            "instrument_key": instrument_key,
            "before": before_raw,
            "candles": candles,
            "count": len(candles),
            "has_more": res.get("has_more", False),
        }))

    cache_key = f"upstox_opt_candle_{instrument_key}_{unit}_{interval}_{from_date}_{to_date}"
    cached = cache.get(cache_key)
    if cached:
        return JsonResponse({
            "status": "ok",
            "source": "upstox_cache",
            "symbol": symbol,
            "strike": strike_float,
            "opt_type": opt_type,
            "instrument_key": instrument_key,
            "candles": cached,
            "count": len(cached)
        })

    upstox_res = fetch_candle_data(instrument_key, unit, interval, to_date, from_date)
    if upstox_res.get("success"):
        candles = parse_candles(upstox_res.get("data", []))
        if candles:
            cache.set(cache_key, candles, timeout=45)
            cache.set(fast_cache_key, {"source": "upstox_cache", "candles": candles}, timeout=45)
        return JsonResponse({
            "status": "ok",
            "source": "upstox",
            "symbol": symbol,
            "strike": strike_float,
            "opt_type": opt_type,
            "instrument_key": instrument_key,
            "candles": candles,
            "count": len(candles)
        })
    else:
        err_msg = upstox_res.get("error", "Upstox API option candle fetch failed")
        print(f"⚠️ UPSTOX OPTION CANDLE ERROR [{symbol} {strike_float} {opt_type}]: {err_msg} - DB hit bypassed.")
        return JsonResponse({
            "status": "error",
            "error": err_msg,
            "candles": [],
            "count": 0,
            "can_retry": True
        }, status=400)


def get_market_view_sr(symbol):
    """
    Returns exact (r_strike, res_status, s_strike, sup_status) matching option_chain_dashboard (dashboard.html)
    """
    from .models import market_view
    from django.core.cache import cache
    from datetime import date
    import datetime as dt_mod

    today_date = date.today()
    sym_upper = symbol.upper()
    mv_data = cache.get(f'market_view_{sym_upper}')
    if not mv_data:
        mv_data = cache.get(f'prev_market_view_entry_{sym_upper}')

    if not mv_data:
        start_ms = int(dt_mod.datetime.combine(today_date, dt_mod.time.min).timestamp() * 1000)
        end_ms = int(dt_mod.datetime.combine(today_date, dt_mod.time.max).timestamp() * 1000)

        mv_obj = (
            market_view.objects
            .filter(underlyingAsset=sym_upper, ltt_index__range=(start_ms, end_ms))
            .order_by('-ltt_index')
            .first()
        )
        if not mv_obj:
            mv_obj = market_view.objects.filter(underlyingAsset=sym_upper).order_by('-ltt_index').first()
        if not mv_obj:
            mv_obj = market_view.objects.order_by('-ltt_index').first()

        if mv_obj:
            mv_data = {
                'resistance_strike': mv_obj.resistance_strike,
                'resistance_status': mv_obj.resistance_status,
                'resistance_status_strike': mv_obj.resistance_status_strike,
                'support_strike': mv_obj.support_strike,
                'support_status': mv_obj.support_status,
                'support_status_strike': mv_obj.support_status_strike,
                'resistance_shifting_status': mv_obj.resistance_shifting_status,
                'support_shifting_status': mv_obj.support_shifting_status,
                'resistance_is_shifted': getattr(mv_obj, 'resistance_is_shifted', False),
                'support_is_shifted': getattr(mv_obj, 'support_is_shifted', False),
            }

    if mv_data:
        r_strike = float(mv_data.get('resistance_strike') or 0)
        s_strike = float(mv_data.get('support_strike') or 0)
        r_status = str(mv_data.get('resistance_status') or 'STRONG')
        s_status = str(mv_data.get('support_status') or 'STRONG')
        r_target = float(mv_data.get('resistance_status_strike') or 0)
        s_target = float(mv_data.get('support_status_strike') or 0)

        r_pct = float(mv_data.get('resistance_percent') or 0.0)
        s_pct = float(mv_data.get('support_percent') or 0.0)
        if r_pct <= 0 and r_status in ['WTB', 'WTT']:
            r_pct = get_weakness_percentage(symbol, r_strike, r_target, 'CE')
        if s_pct <= 0 and s_status in ['WTB', 'WTT']:
            s_pct = get_weakness_percentage(symbol, s_strike, s_target, 'PE')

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

        res_status = format_market_sr_status(r_status, r_strike, r_target, r_pct, is_r_shifted)
        sup_status = format_market_sr_status(s_status, s_strike, s_target, s_pct, is_s_shifted)

        return (r_strike, res_status, s_strike, sup_status)

    return (0, 'Waiting...', 0, 'Waiting...')

# ─────────────────────────────────────────────
_IN_MEMORY_LTP_CACHE = {}

# View 2C: Fast Option LTP from Memory/Redis Cache & Fast Indexed Fallback
# ─────────────────────────────────────────────
def fast_option_ltp_api(request):
    """
    सीधे मेमोरी / Redis Cache (live_nifty_data_{symbol}) या इंडेक्स्ड DB से CE और PE का लाइव LTP उठाता है।
    Real-time instant read (<20ms)!
    """
    import time
    symbol = request.GET.get('symbol', 'NIFTY').strip().upper()
    expiry = request.GET.get('expiry', '').strip()
    try:
        ce_strike = round(float(request.GET.get('ce_strike', 0)))
    except (ValueError, TypeError):
        ce_strike = 0
    try:
        pe_strike = round(float(request.GET.get('pe_strike', 0)))
    except (ValueError, TypeError):
        pe_strike = 0

    now_t = time.time()
    cache_k = (symbol, ce_strike, pe_strike, expiry)
    if cache_k in _IN_MEMORY_LTP_CACHE:
        c_time, c_data = _IN_MEMORY_LTP_CACHE[cache_k]
        throttle_window = 0.8 if c_data.get("source") == "cache" else 2.5
        if now_t - c_time < throttle_window:
            return JsonResponse(c_data)

    ce_ltp = 0.0
    pe_ltp = 0.0
    spot = 0.0
    data_source = "none"

    # 1. 🚀 सीधे Redis / Memory Cache से पढ़ें (0ms Ultra-Fast)
    try:
        live_data = caches['default'].get(f'live_nifty_data_{symbol}')
        spot = caches['default'].get(f'live_nifty_spot_{symbol}')
        if live_data:
            data_source = "cache"
            for r in live_data:
                try:
                    sp = round(float(r.get('Strike_Price', 0)))
                except (ValueError, TypeError):
                    continue
                if sp == ce_strike:
                    ce_ltp = float(r.get('CE_LTP') or 0)
                if sp == pe_strike:
                    pe_ltp = float(r.get('PE_LTP') or 0)
                if (ce_strike <= 0 or ce_ltp > 0) and (pe_strike <= 0 or pe_ltp > 0):
                    break
    except Exception:
        pass

    # 2. ⚡ Fast Bounded DB Lookup (केवल तभी जब कैश में यह स्ट्राइक न मिले)
    # टाइम विंडो बाउंड ताकि फुल टेबल स्कैन कभी न हो और DB न अटके
    if (ce_ltp <= 0 or pe_ltp <= 0) and (ce_strike > 0 or pe_strike > 0):
        try:
            now_dt = timezone.now()
            # केवल हाल के 3 घंटों का डेटा देखें (ताकि फास्ट इंडेक्स यूज हो)
            base_qs = OptionChain.objects.filter(
                Symbol=symbol,
                Time__gte=now_dt - timedelta(hours=3)
            )

            # अगर 3 घंटों में कोई रिकॉर्ड न मिले (उदा. मार्केट बंद / रात / वीकेंड), तो 2 दिन का फॉलबैक
            if not base_qs.exists():
                base_qs = OptionChain.objects.filter(
                    Symbol=symbol,
                    Time__gte=now_dt - timedelta(days=2)
                )

            if expiry:
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b"):
                    try:
                        d_str = expiry if fmt != "%d-%b" else f"{expiry}-{date.today().year}"
                        dt = datetime.strptime(d_str, "%d-%b-%Y" if fmt == "%d-%b" else fmt).date()
                        if base_qs.filter(Expiry_Date=dt).exists():
                            base_qs = base_qs.filter(Expiry_Date=dt)
                            break
                    except Exception:
                        pass

            if ce_strike > 0 and ce_ltp <= 0:
                rec_ce = (
                    base_qs.filter(Strike_Price=ce_strike)
                    .order_by('-Time')
                    .values('CE_LTP', 'Spot_Price')
                    .first()
                )
                if rec_ce:
                    ce_ltp = float(rec_ce.get('CE_LTP') or 0)
                    if not spot and rec_ce.get('Spot_Price'):
                        spot = float(rec_ce.get('Spot_Price'))
                    data_source = "db_fallback"

            if pe_strike > 0 and pe_ltp <= 0:
                rec_pe = (
                    base_qs.filter(Strike_Price=pe_strike)
                    .order_by('-Time')
                    .values('PE_LTP', 'Spot_Price')
                    .first()
                )
                if rec_pe:
                    pe_ltp = float(rec_pe.get('PE_LTP') or 0)
                    if not spot and rec_pe.get('Spot_Price'):
                        spot = float(rec_pe.get('Spot_Price'))
                    data_source = "db_fallback"
        except Exception:
            pass

    # ATM और ±5 स्ट्राइक लिस्ट सीधे कैश / स्पॉट से
    step = 100 if ('BANKNIFTY' in symbol or 'SENSEX' in symbol) else (25 if 'MIDCP' in symbol else 50)
    atm_strike = int(round((spot or 0) / step) * step) if spot else 0
    cached_strikes = []
    if live_data:
        try:
            all_cached_s = sorted(list(set(
                int(round(float(r.get('Strike_Price', 0))))
                for r in live_data
                if r.get('Strike_Price') and float(r.get('Strike_Price', 0)) > 0
            )))
            if all_cached_s and spot:
                atm_i = min(range(len(all_cached_s)), key=lambda i: abs(all_cached_s[i] - spot))
                cached_strikes = all_cached_s[max(0, atm_i - 5): min(len(all_cached_s), atm_i + 6)]
        except Exception:
            pass
    if not cached_strikes and atm_strike:
        cached_strikes = [int(atm_strike + (i * step)) for i in range(-5, 6)]

    # Exact Support / Resistance matching dashboard.html
    r_strike, r_status, s_strike, s_status = get_market_view_sr(symbol)

    resp_data = {
        "status": "ok",
        "symbol": symbol,
        "source": data_source,
        "spot": spot or 0,
        "atm_strike": atm_strike,
        "strikes": cached_strikes,
        "ce_strike": ce_strike,
        "pe_strike": pe_strike,
        "ce_ltp": round(ce_ltp, 2),
        "pe_ltp": round(pe_ltp, 2),
        "r_strike": int(r_strike) if r_strike else 0,
        "r_status": r_status,
        "s_strike": int(s_strike) if s_strike else 0,
        "s_status": s_status,
    }
    _IN_MEMORY_LTP_CACHE[cache_k] = (now_t, resp_data)
    return JsonResponse(resp_data)



# ─────────────────────────────────────────────
# View 3: Symbol Autocomplete Search
# ─────────────────────────────────────────────
@login_required
def symbol_search(request):
    """
    ?q=REL → DB में RELIANCE, RELINFRA आदि ढूंढता है
    Frontend autocomplete के लिए उपयोगी
    """
    query = request.GET.get("q", "").strip()
    if len(query) < 1:
        return JsonResponse({"results": []})

    results = InstrumentStore.objects.filter(
        symbol__icontains=query
    ).values("symbol", "instrument_key", "lot_size", "expiry_dates")[:20]

    return JsonResponse({"results": list(results)})


@login_required
@xframe_options_exempt
def dashboard_chart_view(request):
    """
    यह व्यू अब सिर्फ खाली HTML शेल रेंडर करेगा।
    डेटा लोड करने का सारा काम JS (AJAX) करेगा जिससे पेज इंस्टेंट खुलेगा।
    """
    today = date.today()
    symbol    = request.GET.get("symbol", "NIFTY").strip().upper()
    unit      = request.GET.get("unit", "minutes")
    interval  = request.GET.get("interval", "5")
    
    req_from  = request.GET.get("from_date")
    req_to    = request.GET.get("to_date")
    
    from_date = req_from if req_from else today.isoformat()
    to_date   = req_to if req_to else today.isoformat()

    # बस पैरामीटर्स पास कर रहे हैं, कोई API या DB Call नहीं!
    context = {
        "symbol":         symbol,
        "unit":           unit,
        "interval":       interval,
        "from_date":      from_date,
        "to_date":        to_date,
    }
    return render(request, "mystock/dashboard_chart.html", context)


@login_required
@xframe_options_exempt
def synced_chart_view(request):
    """
    3-Way Synchronized Chart:
    - Main Spot / Index Chart (Candlesticks, S/R, Reversals, Countdown)
    - CE Option Live Candlestick Chart (Strike dropdown, SL/Tgt/Est lines)
    - PE Option Live Candlestick Chart (Strike dropdown, SL/Tgt/Est lines)
    Time, Zoom, Pan, Crosshair & Interval are fully synchronized.
    """
    today = date.today()
    today_str = today.isoformat()
    symbol    = request.GET.get("symbol", "NIFTY").strip().upper()
    unit      = request.GET.get("unit", "minutes")
    interval  = request.GET.get("interval", "5")
    layout_req = request.GET.get("layout", "columns").strip().lower()
    if layout_req in ["split", "16:9"]:
        layout = "split"
    else:
        layout = "columns"

    req_from  = request.GET.get("from_date")
    req_to    = request.GET.get("to_date")
    from_date = req_from if req_from else today_str
    to_date   = req_to if req_to else today_str

    # 1. Latest Spot Price to calculate accurate ATM strike
    live_spot = cache.get(f'live_nifty_spot_{symbol}')
    if not live_spot:
        try:
            sp = OptionChain.objects.filter(Symbol=symbol).order_by('-Time').values_list('Spot_Price', flat=True).first()
            if sp is not None:
                live_spot = float(sp)
        except Exception:
            live_spot = None

    if not live_spot:
        if 'BANKNIFTY' in symbol:
            live_spot = 54000.0
        elif 'SENSEX' in symbol:
            live_spot = 80000.0
        elif 'FINNIFTY' in symbol:
            live_spot = 24700.0
        elif 'MIDCP' in symbol:
            live_spot = 13500.0
        else:
            live_spot = 25400.0

    # 2. Strike Step & ATM
    if 'MIDCP' in symbol:
        step = 25
    elif 'BANKNIFTY' in symbol or 'SENSEX' in symbol:
        step = 100
    else:
        step = 50

    atm_strike = int(round(live_spot / step) * step)

    # 3. Master Levels (R and S) from exact Dashboard logic
    r_strike, r_status, s_strike, s_status = get_market_view_sr(symbol)

    # 4. Resolve Strikes
    strike_param = request.GET.get("strike", "").strip()
    base_strike = float(strike_param) if strike_param else atm_strike
    ce_strike   = float(request.GET.get("ce_strike", "").strip() or base_strike)
    pe_strike   = float(request.GET.get("pe_strike", "").strip() or base_strike)

    ce_rev_strike = float(request.GET.get("ce_rev_strike", "").strip() or (s_strike if s_strike > 0 else (ce_strike - step)))
    pe_rev_strike = float(request.GET.get("pe_rev_strike", "").strip() or (r_strike if r_strike > 0 else (pe_strike + step)))

    # 5. Expiries list (from InstrumentStore and OptionChain)
    expiries = []
    inst = None
    try:
        inst = InstrumentStore.objects.filter(symbol__iexact=symbol).first()
        if inst and inst.option_keys:
            all_exp = sorted(list(inst.option_keys.keys()))
            fut_exp = [e for e in all_exp if e >= today_str]
            past_exp = [e for e in all_exp if e < today_str]
            expiries = fut_exp if fut_exp else list(reversed(past_exp[-10:]))
        if not expiries:
            exp_objs = (
                OptionChain.objects.filter(Symbol=symbol)
                .order_by('-Expiry_Date')
                .values_list('Expiry_Date', flat=True)
                .distinct()[:15]
            )
            expiries = [e.strftime('%Y-%m-%d') if hasattr(e, 'strftime') else str(e) for e in exp_objs if e]
    except Exception as ex:
        print("Expiries query error:", ex)

    req_expiry = request.GET.get("expiry", "").strip()
    expiry = None
    if req_expiry:
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b"):
            try:
                date_str = req_expiry
                if fmt == "%d-%b":
                    date_str = f"{req_expiry}-{today.year}"
                    dt = datetime.strptime(date_str, "%d-%b-%Y")
                else:
                    dt = datetime.strptime(date_str, fmt)
                iso_exp = dt.strftime("%Y-%m-%d")
                if not expiries or iso_exp in expiries:
                    expiry = iso_exp
                    break
            except Exception:
                pass

    if not expiry and expiries:
        expiry = expiries[0]

    # 🟢 5. स्ट्राइक लिस्ट: सीधे Cache (live_nifty_data_{symbol}) से ATM के 5 छोटी और 5 बड़ी स्ट्राइक लें (0 DB Load)
    strikes_list = []
    live_data = caches['default'].get(f'live_nifty_data_{symbol}')
    if live_data:
        try:
            cached_strikes = sorted(list(set(
                int(round(float(r.get('Strike_Price', 0))))
                for r in live_data
                if r.get('Strike_Price') and float(r.get('Strike_Price', 0)) > 0
            )))
            if cached_strikes:
                atm_idx = min(range(len(cached_strikes)), key=lambda i: abs(cached_strikes[i] - live_spot))
                start_i = max(0, atm_idx - 5)
                end_i   = min(len(cached_strikes), atm_idx + 6)
                strikes_list = cached_strikes[start_i:end_i]
        except Exception:
            pass

    # अगर कैश में उपलब्ध न हो तो ATM के ±5 स्टेप्स (5 छोटी और 5 बड़ी स्ट्राइक) लें
    if not strikes_list:
        strikes_list = [int(atm_strike + (i * step)) for i in range(-5, 6)]

    # सुनिश्चित करें कि URL में चयनित CE और PE स्ट्राइक लिस्ट में मौजूद रहें
    if int(ce_strike) not in strikes_list:
        strikes_list.append(int(ce_strike))
    if int(pe_strike) not in strikes_list:
        strikes_list.append(int(pe_strike))
    strikes_list.sort()

    context = {
        "symbol":        symbol,
        "unit":          unit,
        "interval":      interval,
        "strike":        int(base_strike),
        "ce_strike":     int(ce_strike),
        "pe_strike":     int(pe_strike),
        "ce_rev_strike": int(ce_rev_strike),
        "pe_rev_strike": int(pe_rev_strike),
        "spot_price":    round(live_spot, 2),
        "step":          step,
        "expiry":        expiry,
        "expiries":      expiries,
        "strikes_list":  strikes_list,
        "from_date":     from_date,
        "to_date":       to_date,
        "r_strike":      int(r_strike) if r_strike else 0,
        "r_status":      r_status,
        "s_strike":      int(s_strike) if s_strike else 0,
        "s_status":      s_status,
        "layout":        layout,
    }
    return render(request, "mystock/synced_chart.html", context)


"""
views.py  — Resistance / Support Live Dashboard API
====================================================
URLs:
    path('api/resistance/', views.resistance_live_api, name='resistance_live_api'),
    path('resistance/',     views.resistance_dashboard, name='resistance_dashboard'),
"""




# ─────────────────────────────────────────────────────
# IST Helper
# ─────────────────────────────────────────────────────
IST = dt_timezone(timedelta(hours=5, minutes=30))

def to_ist(dt_obj) -> str:
    if dt_obj is None:
        return "—"
    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=dt_timezone.utc)
    return dt_obj.astimezone(IST).strftime("%H:%M:%S")

def today_ist():
    return datetime.now(IST).date()

def now_ist_str() -> str:
    return datetime.now(IST).strftime("%H:%M:%S")


# ─────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────
WTT    = "WTT"
WTB    = "WTB"
STRONG = "STRONG"

"""""
# ─────────────────────────────────────────────────────
# State Machine:
#
#  NORMAL    → WTT/WTB found (p2nd exists) → SHIFTING  (emit "WTT/WTB p2nd")
#  NORMAL    → WTT/WTB found (no p2nd)     → NORMAL    (emit "WTT/WTB pS")
#  NORMAL    → STR/STRONG                  → NORMAL    (emit "strong pS")
#
#  SHIFTING  → pS == shift_strike, WTT/WTB → IN_SHIFTED (emit "Shifted WTT/WTB")
#  SHIFTING  → pS == shift_strike, STR     → NORMAL     (emit "Shifted strong")
#  SHIFTING  → pS != shift_strike, WTT/WTB, p2nd exists → SHIFTING (new shift)
#  SHIFTING  → pS != shift_strike, WTT/WTB, no p2nd     → NORMAL   (emit "WTT/WTB pS")
#  SHIFTING  → pS != shift_strike, STR                  → NORMAL   (emit "Shifted strong")
#
#  IN_SHIFTED → same strike, WTT/WTB, p2nd same   → IN_SHIFTED (emit "Shifted WTT/WTB")
#  IN_SHIFTED → same strike, WTT/WTB, p2nd changed → SHIFTING   (emit "WTT/WTB new_p2nd")
#  IN_SHIFTED → same strike, STR                   → NORMAL     (emit "strong pS")
#  IN_SHIFTED → strike changed, WTT/WTB, p2nd      → SHIFTING   (emit "WTT/WTB p2nd")
#  IN_SHIFTED → strike changed, WTT/WTB, no p2nd   → NORMAL     (emit "WTT/WTB pS")
#  IN_SHIFTED → strike changed, STR                → NORMAL     (emit "strong pS")
# ─────────────────────────────────────────────────────
"""
def _fmt(v):
    """Float → int string if whole number, else float string"""
    if v is None:
        return "—"
    return str(int(v)) if v == int(v) else str(v)


class ResistanceCalculator:
    """
    CE side — lower strike = primary (closer resistance above spot)
    Rule:
      ce_high_oi_strike < ce_high_vol_strike  → OI is primary
      ce_high_oi_strike > ce_high_vol_strike  → Vol is primary
    Both-WTT threshold : दोनों WTT
    Any-WTB threshold  : कोई एक WTB (या दोनों)
    """

    def __init__(self): self.reset()

    def reset(self):
        self._shifting     = False
        self._shift_strike = None
        self._shift_wt     = None
        self._in_shifted   = False
        self._shifted_wt   = None
        self._prev_p2nd    = None
        self._prev_label   = None

    def calculate(self, row_dict):
        label, source = self._compute(row_dict)
        self._prev_label = label
        return label, source

    # ── Source label ────────────────────────────────
    def _src(self, ptype, pS):
        return f"Resistance ({ptype}){_fmt(pS)}"

    # ── Enter SHIFTING ──────────────────────────────
    def _do_shift(self, shift_to, wt, src):
        self._shifting     = True
        self._in_shifted   = False
        self._shift_strike = shift_to
        self._shift_wt     = wt
        self._prev_p2nd    = None
        return f"Resistance {wt} {_fmt(shift_to)}", src

    # ── Reset all states ────────────────────────────
    def _reset(self):
        self._shifting     = False
        self._shift_strike = None
        self._shift_wt     = None
        self._in_shifted   = False
        self._shifted_wt   = None
        self._prev_p2nd    = None

    # ── Core compute ────────────────────────────────
    def _compute(self, r):
        vs    = r.get("ce_high_vol_strike")
        os_   = r.get("ce_high_oi_strike")
        vStat = (r.get("ce_vol_status") or "").upper()
        oStat = (r.get("ce_oi_status")  or "").upper()

        # ════════════════════════════════════════
        # CASE 1: Same Strike (Both)
        # ════════════════════════════════════════
        if vs is not None and os_ is not None and vs == os_:
            pS     = vs
            src    = self._src("Both", pS)

            # दोनों WTT → WTT shift
            if vStat == WTT and oStat == WTT:
                target = r.get("ce_2nd_high_vol_strike") or r.get("ce_2nd_high_oi_strike")
                # FIX: IN_SHIFTED उसी primary strike (pS) पर → Shifted state preserve करो
                if target and self._in_shifted and self._shift_strike == pS:
                    self._shifted_wt = WTT
                    self._prev_p2nd = target
                    return f"Resistance Shifted WTT {_fmt(target)}", src
                self._reset()
                if target:
                    return self._do_shift(target, WTT, src)
                return f"Resistance WTT {_fmt(pS)}", src

            # कोई एक (या दोनों) WTB → WTB shift
            if vStat == WTB or oStat == WTB:
                if vStat == WTB and oStat == WTB:
                    target = r.get("ce_2nd_high_vol_strike") or r.get("ce_2nd_high_oi_strike")
                elif vStat == WTB:
                    target = r.get("ce_2nd_high_vol_strike")
                else:
                    target = r.get("ce_2nd_high_oi_strike")
                # FIX: IN_SHIFTED उसी primary strike (pS) पर → Shifted state preserve करो
                if target and self._in_shifted and self._shift_strike == pS:
                    self._shifted_wt = WTB
                    self._prev_p2nd = target
                    return f"Resistance Shifted WTB {_fmt(target)}", src
                self._reset()
                if target:
                    return self._do_shift(target, WTB, src)
                return f"Resistance WTB {_fmt(pS)}", src

            # STR / neutral
            self._reset()
            return "Resistance Both strong", src

        # ════════════════════════════════════════
        # CASE 2: Different Strikes
        # CE में lower strike = primary (closer to spot)
        # ════════════════════════════════════════
        if vs is not None and os_ is not None:
            if vs < os_:
                # Vol is lower → Vol primary
                pS, pStat, p2nd, pType = vs,  vStat, r.get("ce_2nd_high_vol_strike"), "Vol"
            else:
                # OI is lower → OI primary
                pS, pStat, p2nd, pType = os_, oStat, r.get("ce_2nd_high_oi_strike"),  "OI"
        elif vs is not None:
            pS, pStat, p2nd, pType = vs,  vStat, r.get("ce_2nd_high_vol_strike"), "Vol"
        else:
            pS, pStat, p2nd, pType = os_, oStat, r.get("ce_2nd_high_oi_strike"),  "OI"

        src = self._src(pType, pS)

        # ── IN_SHIFTED state ─────────────────────
        if self._in_shifted:
            if pS == self._shift_strike:
                if pStat in (WTT, WTB):
                    # BUG 4 FIX: p2nd != prev_p2nd (None→X, X→None, X→Y सभी catch)
                    if p2nd != self._prev_p2nd:
                        self._in_shifted = False
                        if p2nd is not None:
                            # नई 2nd strike → fresh shift
                            return self._do_shift(p2nd, pStat, src)
                        else:
                            # 2nd strike गायब → plain WTT/WTB
                            self._reset()
                            return f"Resistance {pStat} {_fmt(pS)}", src
                    # Same 2nd → continue Shifted
                    self._shifted_wt = pStat
                    self._prev_p2nd  = p2nd
                    # return f"Resistance Shifted {pStat} {_fmt(pS)}", src
                    return f"Resistance Shifted {pStat} {_fmt(p2nd if p2nd else pS)}", src
                else:
                    # STR at shifted strike → strong
                    self._reset()
                    return f"Resistance strong {_fmt(pS)}", src
            else:
                # Strike बदल गई
                self._in_shifted = False
                if pStat in (WTT, WTB):
                    if p2nd:
                        return self._do_shift(p2nd, pStat, src)
                    # BUG 5 FIX: no p2nd → plain WTT/WTB
                    self._reset()
                    return f"Resistance {pStat} {_fmt(pS)}", src
                self._reset()
                return f"Resistance strong {_fmt(pS)}", src

        # ── SHIFTING state ───────────────────────
        if self._shifting:
            if pS == self._shift_strike:
                if pStat in (WTT, WTB):
                    # Shift strike high बन गई → IN_SHIFTED
                    self._shifting   = False
                    self._in_shifted = True
                    self._shifted_wt = pStat
                    self._prev_p2nd  = p2nd
                    # return f"Resistance Shifted {pStat} {_fmt(pS)}", src
                    return f"Resistance Shifted {pStat} {_fmt(p2nd if p2nd else pS)}", src
                else:
                    # STR at shift strike → Shifted strong
                    self._reset()
                    # return "Resistance Shifted strong", src
                    return f"Resistance strong {_fmt(pS)}", src
            else:
                # अलग strike
                if pStat in (WTT, WTB) and p2nd:
                    # New shift
                    return self._do_shift(p2nd, pStat, src)
                if pStat in (WTT, WTB) and not p2nd:
                    # BUG 5 FIX: WTT/WTB लेकिन p2nd नहीं → plain WTT/WTB
                    self._reset()
                    return f"Resistance {pStat} {_fmt(pS)}", src
                # STR / no 2nd → Shifted strong
                self._reset()
                # return "Resistance Shifted strong", src
                return f"Resistance strong {_fmt(pS)}", src

        # ── NORMAL state ─────────────────────────
        if pStat == WTT:
            if p2nd:
                return self._do_shift(p2nd, WTT, src)
            # BUG 2 FIX: WTT लेकिन p2nd नहीं → WTT दिखाओ, "strong" नहीं
            return f"Resistance WTT {_fmt(pS)}", src

        if pStat == WTB:
            if p2nd:
                return self._do_shift(p2nd, WTB, src)
            # BUG 2 FIX
            return f"Resistance WTB {_fmt(pS)}", src

        self._reset()
        return f"Resistance strong {_fmt(pS)}", src


# ─────────────────────────────────────────────────────
# Support Calculator (PE)
# PE में higher strike = primary (closer support below spot)
#
# *** BUG 1 FIX — Both-case WTT/WTB logic Resistance से अलग है: ***
#   Support Both: दोनों WTB → WTB shift
#                 कोई एक WTT → WTT shift   ← Resistance का उल्टा!
# ─────────────────────────────────────────────────────
class SupportCalculator:
    def __init__(self): self.reset()

    def reset(self):
        self._shifting     = False
        self._shift_strike = None
        self._shift_wt     = None
        self._in_shifted   = False
        self._shifted_wt   = None
        self._prev_p2nd    = None
        self._prev_label   = None

    def calculate(self, row_dict):
        label, source = self._compute(row_dict)
        self._prev_label = label
        return label, source

    def _src(self, ptype, pS):
        return f"Support ({ptype}){_fmt(pS)}"

    def _do_shift(self, shift_to, wt, src):
        self._shifting     = True
        self._in_shifted   = False
        self._shift_strike = shift_to
        self._shift_wt     = wt
        self._prev_p2nd    = None
        return f"Support {wt} {_fmt(shift_to)}", src

    def _reset(self):
        self._shifting     = False
        self._shift_strike = None
        self._shift_wt     = None
        self._in_shifted   = False
        self._shifted_wt   = None
        self._prev_p2nd    = None

    def _compute(self, r):
        vs    = r.get("pe_high_vol_strike")
        os_   = r.get("pe_high_oi_strike")
        vStat = (r.get("pe_vol_status") or "").upper()
        oStat = (r.get("pe_oi_status")  or "").upper()

        # ════════════════════════════════════════
        # CASE 1: Same Strike (Both)
        # ════════════════════════════════════════
        if vs is not None and os_ is not None and vs == os_:
            pS     = vs
            src    = self._src("Both", pS)

            # दोनों WTB → WTB shift
            if vStat == WTB and oStat == WTB:
                target = r.get("pe_2nd_high_vol_strike") or r.get("pe_2nd_high_oi_strike")
                # FIX: IN_SHIFTED उसी primary strike (pS) पर → Shifted state preserve करो
                if target and self._in_shifted and self._shift_strike == pS:
                    self._shifted_wt = WTB
                    self._prev_p2nd = target
                    return f"Support Shifted WTB {_fmt(target)}", src
                self._reset()
                if target:
                    return self._do_shift(target, WTB, src)
                return f"Support WTB {_fmt(pS)}", src

            # कोई एक (या दोनों) WTT → WTT shift
            if vStat == WTT or oStat == WTT:
                if vStat == WTT and oStat == WTT:
                    target = r.get("pe_2nd_high_vol_strike") or r.get("pe_2nd_high_oi_strike")
                elif vStat == WTT:
                    target = r.get("pe_2nd_high_vol_strike")
                else:
                    target = r.get("pe_2nd_high_oi_strike")
                # FIX: IN_SHIFTED उसी primary strike (pS) पर → Shifted state preserve करो
                if target and self._in_shifted and self._shift_strike == pS:
                    self._shifted_wt = WTT
                    self._prev_p2nd = target
                    return f"Support Shifted WTT {_fmt(target)}", src
                self._reset()
                if target:
                    return self._do_shift(target, WTT, src)
                return f"Support WTT {_fmt(pS)}", src

        # ════════════════════════════════════════
        # CASE 2: Different Strikes
        # PE में higher strike = primary (closer to spot from below)
        # ════════════════════════════════════════
        if vs is not None and os_ is not None:
            if vs > os_:
                pS, pStat, p2nd, pType = vs,  vStat, r.get("pe_2nd_high_vol_strike"), "Vol"
            else:
                pS, pStat, p2nd, pType = os_, oStat, r.get("pe_2nd_high_oi_strike"),  "OI"
        elif vs is not None:
            pS, pStat, p2nd, pType = vs,  vStat, r.get("pe_2nd_high_vol_strike"), "Vol"
        else:
            pS, pStat, p2nd, pType = os_, oStat, r.get("pe_2nd_high_oi_strike"),  "OI"

        src = self._src(pType, pS)

        # ── IN_SHIFTED state ─────────────────────
        if self._in_shifted:
            if pS == self._shift_strike:
                if pStat in (WTT, WTB):
                    # BUG 4 FIX: p2nd का कोई भी change catch करो
                    if p2nd != self._prev_p2nd:
                        self._in_shifted = False
                        if p2nd is not None:
                            return self._do_shift(p2nd, pStat, src)
                        else:
                            self._reset()
                            return f"Support {pStat} {_fmt(pS)}", src
                    self._shifted_wt = pStat
                    self._prev_p2nd  = p2nd
                    # return f"Support Shifted {pStat} {_fmt(pS)}", src
                    return f"Support Shifted {pStat} {_fmt(p2nd if p2nd else pS)}", src
                else:
                    self._reset()
                    return f"Support strong {_fmt(pS)}", src
            else:
                self._in_shifted = False
                if pStat in (WTT, WTB):
                    if p2nd:
                        return self._do_shift(p2nd, pStat, src)
                    # BUG 5 FIX
                    self._reset()
                    return f"Support {pStat} {_fmt(pS)}", src
                self._reset()
                return f"Support strong {_fmt(pS)}", src

        # ── SHIFTING state ───────────────────────
        if self._shifting:
            if pS == self._shift_strike:
                if pStat in (WTT, WTB):
                    self._shifting   = False
                    self._in_shifted = True
                    self._shifted_wt = pStat
                    self._prev_p2nd  = p2nd
                    # return f"Support Shifted {pStat} {_fmt(pS)}", src
                    return f"Support Shifted {pStat} {_fmt(p2nd if p2nd else pS)}", src
                else:
                    self._reset()
                    # return "Support Shifted strong", src
                    return f"Support strong {_fmt(pS)}", src
            else:
                if pStat in (WTT, WTB) and p2nd:
                    return self._do_shift(p2nd, pStat, src)
                if pStat in (WTT, WTB) and not p2nd:
                    # BUG 5 FIX
                    self._reset()
                    return f"Support {pStat} {_fmt(pS)}", src
                self._reset()
                # return "Support Shifted strong", src
                return f"Support strong {_fmt(pS)}", src

        # ── NORMAL state ─────────────────────────
        if pStat == WTT:
            if p2nd:
                return self._do_shift(p2nd, WTT, src)
            # BUG 2 FIX
            return f"Support WTT {_fmt(pS)}", src

        if pStat == WTB:
            if p2nd:
                return self._do_shift(p2nd, WTB, src)
            # BUG 2 FIX
            return f"Support WTB {_fmt(pS)}", src

        self._reset()
        return f"Support strong {_fmt(pS)}", src


# ─────────────────────────────────────────────────────
# Per-symbol calculator cache
# ─────────────────────────────────────────────────────
_CALC_CACHE = {}

def _get_calculators(symbol: str, today):
    if symbol in _CALC_CACHE:
        cached_date, res_calc, sup_calc = _CALC_CACHE[symbol]
        if cached_date == today:
            return res_calc, sup_calc
    res_calc = ResistanceCalculator()
    sup_calc = SupportCalculator()
    _CALC_CACHE[symbol] = (today, res_calc, sup_calc)
    return res_calc, sup_calc


def _row_to_dict(obj):
    return {
        "ce_high_vol_strike":      obj.ce_high_vol_strike,
        "ce_vol_status":           obj.ce_vol_status,
        "ce_2nd_high_vol_strike":  obj.ce_2nd_high_vol_strike,
        "ce_high_oi_strike":       obj.ce_high_oi_strike,
        "ce_oi_status":            obj.ce_oi_status,
        "ce_2nd_high_oi_strike":   obj.ce_2nd_high_oi_strike,
        "pe_high_vol_strike":      obj.pe_high_vol_strike,
        "pe_vol_status":           obj.pe_vol_status,
        "pe_2nd_high_vol_strike":  obj.pe_2nd_high_vol_strike,
        "pe_high_oi_strike":       obj.pe_high_oi_strike,
        "pe_oi_status":            obj.pe_oi_status,
        "pe_2nd_high_oi_strike":   obj.pe_2nd_high_oi_strike,
    }


# ─────────────────────────────────────────────────────
# API View
# ─────────────────────────────────────────────────────
@require_GET
def resistance_live_api(request):
    symbol = request.GET.get("symbol", "NIFTY").upper()
    limit  = min(int(request.GET.get("limit", 50)), 200)
    today  = today_ist() #-timedelta(days=1)

    qs = (LiveSRData.objects
          .filter(Time__date=today, Symbol=symbol)
          .order_by("Time"))

    res_calc, sup_calc = _get_calculators(symbol, today)
    res_calc.reset()
    sup_calc.reset()

    all_rows  = list(qs)
    processed = []

    for obj in all_rows:
        rd = _row_to_dict(obj)
        resistance, res_source = res_calc.calculate(rd)
        support,    sup_source = sup_calc.calculate(rd)

        processed.append({
            "time":   to_ist(obj.Time),
            "spot":   obj.Spot_Price,
            "expiry": obj.Expiry_Date or "",
            # CE
            "ce_vol_strike": obj.ce_high_vol_strike,
            "ce_vol_status": obj.ce_vol_status or "",
            "ce_vol_2nd":    obj.ce_2nd_high_vol_strike,
            "ce_oi_strike":  obj.ce_high_oi_strike,
            "ce_oi_status":  obj.ce_oi_status or "",
            "ce_oi_2nd":     obj.ce_2nd_high_oi_strike,
            # PE
            "pe_vol_strike": obj.pe_high_vol_strike,
            "pe_vol_status": obj.pe_vol_status or "",
            "pe_vol_2nd":    obj.pe_2nd_high_vol_strike,
            "pe_oi_strike":  obj.pe_high_oi_strike,
            "pe_oi_status":  obj.pe_oi_status or "",
            "pe_oi_2nd":     obj.pe_2nd_high_oi_strike,
            # Calculated
            "resistance":  resistance,
            "res_source":  res_source,
            "support":     support,
            "sup_source":  sup_source,
        })

    result = list(reversed(processed[-limit:]))

    return JsonResponse({
        "symbol":      symbol,
        "date":        str(today),
        "total_rows":  len(all_rows),
        "rows":        result,
        "latest":      result[0] if result else None,
        "server_time": now_ist_str(),
    })


# ─────────────────────────────────────────────────────
# Dashboard View
# ─────────────────────────────────────────────────────
@login_required
def resistance_dashboard(request):
    return render(request, "mystock/resistance_dashboard.html")

# Dashboard के लिए एक अलग व्यू जो Support और Resistance दोनों दिखाएगा। 
# यह व्यू एक HTML पेज रेंडर करेगा जिसमें एक कैलेंडर होगा, जिससे यूज़र किसी भी दिन का डेटा देख सकेगा। 
# डेटाबेस से डेटा फ़िल्टर करने के लिए चुनी गई तारीख का उपयोग किया जाएगा।
@login_required
def support_resistance_view(request):
    # IST टाइमज़ोन सेट करें
    ist_timezone = pytz.timezone('Asia/Kolkata')
    today_date = datetime.now(ist_timezone).date()
    
    # HTML फॉर्म से चुनी गई तारीख प्राप्त करें
    selected_date_str = request.GET.get('date')
    
    if selected_date_str:
        # अगर यूज़र ने कैलेंडर से तारीख चुनी है
        selected_date = datetime.strptime(selected_date_str, '%Y-%m-%d').date()
    else:
        # अगर कोई तारीख नहीं चुनी गई है, तो आज की तारीख लें
        selected_date = today_date

    # चुनी गई तारीख के आधार पर डेटाबेस से डेटा फ़िल्टर करें
    sr_data_list = LiveSRData.objects.filter(Time__date=selected_date).order_by('-Time')
    
    context = {
        'sr_data': sr_data_list,
        # HTML के कैलेंडर में वही तारीख दिखाने के लिए इसे स्ट्रिंग में बदल कर भेज रहे हैं
        'selected_date': selected_date.strftime('%Y-%m-%d') 
    }
    
    return render(request, 'mystock/sr_data_page.html', context)


@login_required
def live_trades_view(request):
    symbol = request.GET.get('symbol', 'NIFTY').upper()

    # ✅ हमेशा आज की date
    today = timezone.now().date()
    day_start = timezone.make_aware(datetime.combine(today, dt_time.min))
    day_end   = timezone.make_aware(datetime.combine(today, dt_time.max))

    # ALL mode: JS सभी symbols fetch करेगा — यहाँ सिर्फ context pass करो
    if symbol == 'ALL':
        trades = PaperTrade.objects.none()
    else:
        trades = PaperTrade.objects.filter(
            symbol=symbol, trade_date=today
        ).order_by('-entry_time')

    total_trades = trades.count()
    wins   = trades.filter(result='TARGET').count()
    losses = trades.filter(result='SL').count()
    net_pnl = trades.exclude(result='SKIPPED').aggregate(total=Sum('pnl'))['total'] or 0.0

    # Cache से Spot Price
    current_spot = cache.get(f'live_nifty_spot_{symbol}')
    if not current_spot:
        latest_oc = OptionChain.objects.filter(
            Symbol=symbol, Time__gte=day_start, Time__lte=day_end
        ).only('Spot_Price', 'Time').order_by('-Time').first()
        current_spot = latest_oc.Spot_Price if latest_oc else None

    settings, _ = BotSettings.objects.get_or_create(id=1)
    db_user_name = getattr(settings, 'user_name', 'बॉस')

    # Monika के लिए logged-in user का नाम
    u = request.user
    monika_user_name = (u.first_name.strip() if u.first_name and u.first_name.strip()
                        else u.username.strip() if u.is_authenticated else db_user_name)

    master_levels = get_master_levels(symbol, today, use_cache=True) if symbol != 'ALL' else None
    r_info = master_levels.get("R", {}) if master_levels else {}
    s_info = master_levels.get("S", {}) if master_levels else {}
    r_level = float(r_info.get("entry")) if r_info.get("entry") else None
    s_level = float(s_info.get("entry")) if s_info.get("entry") else None
    r_strike = r_info.get("strike")
    s_strike = s_info.get("strike")
    r_status = r_info.get("status")
    s_status = s_info.get("status")
    scenario_no = master_levels.get("scenario_no") if master_levels else None
    final_view = master_levels.get("final_view") if master_levels else None

    try:
        spot_f = float(current_spot) if current_spot is not None else None
    except (ValueError, TypeError):
        spot_f = None

    abs_dist_r = round(abs(spot_f - r_level), 2) if (spot_f is not None and r_level is not None) else None
    abs_dist_s = round(abs(spot_f - s_level), 2) if (spot_f is not None and s_level is not None) else None
    is_r_closer = (abs_dist_r < abs_dist_s) if (abs_dist_r is not None and abs_dist_s is not None) else False

    context = {
        'trades': trades,
        'symbol': symbol,
        'selected_date': today.strftime('%Y-%m-%d'),
        'total_trades': total_trades,
        'wins': wins,
        'losses': losses,
        'net_pnl': round(net_pnl, 2),
        'spot': current_spot,
        'r_level': r_level,
        's_level': s_level,
        'r_strike': r_strike,
        's_strike': s_strike,
        'r_status': r_status,
        's_status': s_status,
        'scenario_no': scenario_no,
        'final_view': final_view,
        'abs_dist_r': abs_dist_r,
        'abs_dist_s': abs_dist_s,
        'dir_r': '',
        'dir_s': '',
        'is_r_closer': is_r_closer,
        'user_name': db_user_name,
        'monika_user_name': monika_user_name,
    }

    return render(request, 'mystock/live_trades.html', context)


from asgiref.sync import sync_to_async
from django.http import JsonResponse

@login_required
async def dashboard_data_api(request):
    """
    Async wrapper — ASGI (Daphne) server में sync DB calls को
    thread pool में चलाता है ताकि event loop block न हो।
    """
    return await sync_to_async(_dashboard_data_api_sync, thread_sensitive=True)(request)

STEP_MAP = {'NIFTY': 50, 'BANKNIFTY': 100, 'FINNIFTY': 50, 'MIDCPNIFTY': 25, 'SENSEX': 100}
def _dashboard_data_api_sync(request):
    symbol = request.GET.get('symbol', 'NIFTY').upper()
    date_str = request.GET.get('date')

    # 🚀 1. कैश की (Cache Key) बनाएँ
    cache_key = f"dashboard_api_{symbol}_{date_str}"
    
    # 🚀 2. चेक करें कि क्या डेटा पहले से कैश में है?
    cached_data = cache.get(cache_key)
    if cached_data:
        return JsonResponse(sanitize_json_data(cached_data)) # ✅ Infinity fix: cache hit पर भी sanitize
    
    if date_str:
        selected_date = timezone.datetime.strptime(date_str, '%Y-%m-%d').date()
    else:
        selected_date = timezone.now().date()

    day_start = timezone.make_aware(datetime.combine(selected_date, dt_time.min))
    day_end   = timezone.make_aware(datetime.combine(selected_date, dt_time.max))

    # 🚀 3. Latest Spot Price (Super Fast Approach)
    current_spot = cache.get(f'live_nifty_spot_{symbol}')
    latest_oc = None  # UnboundLocalError से बचने के लिए इसे None सेट किया गया है
    
    if not current_spot:
        print(f"Cache में Spot Price नहीं मिला, DB से ले रहे हैं... ({symbol} {selected_date})")
        latest_oc = OptionChain.objects.filter(
            Symbol=symbol, Time__gte=day_start, Time__lte=day_end
        ).only('Spot_Price', 'Time').order_by('-Time').first()
        current_spot = latest_oc.Spot_Price if latest_oc else None

    # 4. MASTER LEVELS (Directly from Cache)
    master_levels = get_master_levels(symbol, selected_date, use_cache=True)
    # STEP_MAP = {'NIFTY': 50, 'BANKNIFTY': 100, 'FINNIFTY': 50, 'MIDCPNIFTY': 25, 'SENSEX': 100}
    step = STEP_MAP.get(symbol, 50)

    # 5. Trades Query
    trades_qs = PaperTrade.objects.filter(
        symbol=symbol, trade_date=selected_date
    ).order_by('-entry_time')

    
    total_pnl = 0.0
    total_pnl_rupees = 0.0 
    trades_list = []

    # 🟢 1. InstrumentStore से डायनामिक लॉट साइज़ निकालें
    try:
        inst = InstrumentStore.objects.get(symbol=symbol)
        dynamic_lot_size = inst.lot_size
    except InstrumentStore.DoesNotExist:
        # 🟢 डिक्शनरी का उपयोग करें
        LOT_DEFAULTS = {'NIFTY': 65, 'BANKNIFTY': 30, 'FINNIFTY': 60, 'MIDCPNIFTY': 120}
        dynamic_lot_size = LOT_DEFAULTS.get(symbol, 65)  # अगर किसी वजह से DB में न मिले, तो डिफ़ॉल्ट 65 रखें

    bot_settings = get_bot_settings()
    target_pts    = float(bot_settings.default_target)
    sl_pts        = float(bot_settings.default_sl)
    target_buffer = float(bot_settings.target_buffer)
    sl_buffer     = float(bot_settings.sl_buffer)

    for tr in trades_qs:
        current_pnl = float(tr.pnl) if tr.pnl else 0.0
        
        # 🟢 2. अगर ट्रेड में लॉट साइज़ सेव है तो वो लें, वरना InstrumentStore वाला असली लॉट साइज़ लें
        trade_lot_size = tr.lot_size if getattr(tr, 'lot_size', None) else dynamic_lot_size

        if tr.result == 'OPEN' and current_spot:
            if tr.trade_type == 'PUT':
                current_pnl = float(tr.entry_spot) - float(current_spot)
            elif tr.trade_type == 'CALL':
                current_pnl = float(current_spot) - float(tr.entry_spot)
        
       
                
        # 🟢 रुपयों में कैलकुलेशन
        if tr.result == 'OPEN':
            current_pnl_rupees = current_pnl * trade_lot_size
        else:
            current_pnl_rupees = float(tr.pnl_rupees) if getattr(tr, 'pnl_rupees', None) else (current_pnl * trade_lot_size)

        total_pnl += current_pnl
        total_pnl_rupees += current_pnl_rupees # 👈 टोटल रुपयों में जोड़ें

        trade_side = "R" if tr.trade_type == "PUT" else "S"
        entry_strike = float(tr.entry_strike) if tr.entry_strike else None

        # ✅ SUPER OPTIMIZATION: क्लोज़्ड ट्रेड के लिए बार-बार लाइव डेटा नहीं निकालना है
        trade_target = None
        trade_sl = None

        if tr.result == 'OPEN':
            # 🟢 सिर्फ OPEN ट्रेड के लिए लाइव Cache/DB से डेटा निकालें
            raw_target = None
            raw_sl = None
            if entry_strike:
                if tr.trade_type == 'PUT':
                    raw_target = get_rev_val_for_dashboard(symbol, selected_date, entry_strike - step, 'CE')
                    raw_sl     = get_rev_val_for_dashboard(symbol, selected_date, entry_strike + step, 'CE')
                else:
                    raw_target = get_rev_val_for_dashboard(symbol, selected_date, entry_strike + step, 'PE')
                    raw_sl     = get_rev_val_for_dashboard(symbol, selected_date, entry_strike - step, 'PE')
                
            # Fallback: अगर लाइव वैल्यू न मिले
            if raw_target is None and master_levels:
                raw_target = master_levels[trade_side]["target"]
            if raw_sl is None and master_levels:
                raw_sl = master_levels[trade_side]["sl"]

            trade_target, trade_sl = compute_buffered_exit_levels(
                tr.trade_type,
                tr.entry_spot,
                raw_target,
                raw_sl,
                target_pts,
                sl_pts,
                target_buffer,
                sl_buffer,
            )
        else:
            # 🔴 CLOSED ट्रेड के लिए: सीधे ट्रेड की एंट्री प्राइस से फिक्स (स्टैटिक) टारगेट/SL निकाल लें 
            if tr.trade_type == 'PUT':
                trade_target = float(tr.entry_spot) - target_pts
                trade_sl     = float(tr.entry_spot) + sl_pts
            else:
                trade_target = float(tr.entry_spot) + target_pts
                trade_sl     = float(tr.entry_spot) - sl_pts

        
        if trade_target is None:
            trade_target = (float(tr.entry_spot) - target_pts) if tr.trade_type == 'PUT' else (float(tr.entry_spot) + target_pts)
        if trade_sl is None:
            trade_sl = (float(tr.entry_spot) + sl_pts) if tr.trade_type == 'PUT' else (float(tr.entry_spot) - sl_pts)

        trades_list.append({
            'type': tr.trade_type,
            'entry_time': localtime(tr.entry_time).strftime('%H:%M:%S') if tr.entry_time else '—',
            'trigger_level': tr.trigger_level,
            'trigger_price': round(float(tr.trigger_price), 2) if tr.trigger_price else 0,
            'entry_spot': round(float(tr.entry_spot), 2) if tr.entry_spot else 0,
            'exit_time': localtime(tr.exit_time).strftime('%H:%M:%S') if tr.exit_time else '—',
            'exit_spot': round(float(tr.exit_spot), 2) if tr.exit_spot else None,
            'result': tr.result,
            'pnl': round(current_pnl, 2),
            'pnl_rupees': round(current_pnl_rupees, 2), # 👈 JSON में रुपये भेजें
            'target': round(trade_target, 2),
            'sl': round(trade_sl, 2),
            'entry_strike': tr.entry_strike,
            'scenario_no': tr.scenario_no,  # 👈 Case Number — SL analysis के लिए
        })

    # 6. Bot Status
    try:
        symbol_bot_name = f"{symbol.lower()}_bot"
        ctrl, _ = SyncControl.objects.get_or_create(name=symbol_bot_name)
        bot_active = ctrl.is_active
    except Exception:
        bot_active = False

    
    r_info = master_levels.get("R", {}) if master_levels else {}
    s_info = master_levels.get("S", {}) if master_levels else {}

    r_tgt_raw = r_info.get("target")
    r_sl_raw  = r_info.get("sl")
    s_tgt_raw = s_info.get("target")
    s_sl_raw  = s_info.get("sl")

    # 🚀 7. रिस्पॉन्स डेटा
    response_data = {
        'server_time': localtime(timezone.now()).strftime('%H:%M:%S'),
        'bot_active': bot_active,
        'total_pnl': round(total_pnl, 2),
        'total_pnl_rupees': round(total_pnl_rupees, 2),
        'triggers': {
            'spot': current_spot,
            'r_trigger': r_info.get("entry"),
            'r_strike': r_info.get("strike", 0),
            'r_status': r_info.get("status") or '—',
            'r_target': round(float(r_tgt_raw) + target_buffer, 2) if r_tgt_raw else None,
            'r_sl': round(float(r_sl_raw) + sl_buffer, 2) if r_sl_raw else None,
            's_trigger': s_info.get("entry"),
            's_strike': s_info.get("strike", 0),
            's_status': s_info.get("status") or '—',
            's_target': round(float(s_tgt_raw) - target_buffer, 2) if s_tgt_raw else None,
            's_sl': round(float(s_sl_raw) - sl_buffer, 2) if s_sl_raw else None,
            'scenario_no': master_levels.get("scenario_no") if master_levels else None,
            'final_view': master_levels.get("final_view") if master_levels else None,
            'data_time': latest_oc.Time.isoformat() if latest_oc else localtime(timezone.now()).isoformat(),
        },
        'trades': trades_list,
    }

    # 🟢 BACKEND FIX: JSON में भेजने से पहले Infinity को साफ़ करें
    response_data = sanitize_json_data(response_data)

    # 🚀 8. डायनामिक कैश टाइमिंग (Smart Caching)
    has_open_trade = any(t['result'] == 'OPEN' for t in trades_list)
    cache_timeout = 2 if has_open_trade else 5 
    
    cache.set(cache_key, response_data, cache_timeout)
    
    return JsonResponse(response_data)


def get_rev_val_for_dashboard(symbol, selected_date, strike, side):
    """
    Dashboard के लिए किसी specific strike की reversal value निकालना।
    (Optimized & Bug-Free Version)
    """
    symbol_upper = symbol.upper()
    cache_key = f"rev_val_{symbol_upper}_{selected_date}_{strike}_{side}"
    
    cached_val = cache.get(cache_key)
    if cached_val is not None:
        return cached_val

    # ✅ Bug #4 Fix: try block से बाहर
    today = timezone.now().date()
    result = None

    try:
        if selected_date == today:
            history_key = f"moving_history_all_{symbol_upper}"
            # ✅ Bug #1 Fix: SmartCache इस्तेमाल करें
            history_data = cache.get(history_key)
            
            if history_data:
                strike_float = float(strike)
                if strike_float in history_data:
                    hist_key = 'ce_hist' if side == 'CE' else 'pe_hist'
                    full_hist = history_data[strike_float].get(hist_key, [])
                    for tick in reversed(full_hist):
                        val = float(tick.get('value', 0))
                        if val > 0:
                            result = round(val, 2)
                            break
                            
        if result is None:
            print(f"🔴 DB HIT for {symbol_upper} {strike} {side}")
            col_name = 'Reversl_Ce' if side == 'CE' else 'Reversl_Pe'
            val = (
                OptionChain.objects
                .filter(Symbol=symbol_upper, Time__date=selected_date, Strike_Price=strike)
                .order_by('-Time')
                .values_list(col_name, flat=True)
                .first()
            )
            if val and float(val) > 0:
                result = round(float(val), 2)
                
    # ✅ Bug #2 Fix: Exception log करें
    except Exception as e:
        print(f"⚠️ get_rev_val_for_dashboard Error | {symbol_upper} {strike} {side} | {e}")
        
    if result is not None:
        # ✅ Bug #3 Fix: Dynamic timeout (Live = 5s, Historical = 5mins)
        timeout = 5 if selected_date == today else 300
        cache.set(cache_key, result, timeout)
        
    return result



@admin_only
@csrf_exempt
def skip_trade_api(request):
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            symbol = data.get('symbol', 'NIFTY').upper()
            trade_type = data.get('type')  # 'R' या 'S'
            price = float(data.get('price', 0))
            
            selected_date = timezone.now().date()
            
            # एक डमी ट्रेड सेव करें ताकि बॉट इसे "Already Traded" मानकर इग्नोर कर दे
            if trade_type == 'R':
                PaperTrade.objects.create(
                    symbol=symbol, trade_date=selected_date, trade_type='PUT',
                    entry_time=timezone.now(), entry_spot=price, 
                    trigger_level='R', trigger_price=price, result='SKIPPED', pnl=0.0
                )
            elif trade_type == 'S':
                PaperTrade.objects.create(
                    symbol=symbol, trade_date=selected_date, trade_type='CALL',
                    entry_time=timezone.now(), entry_spot=price, 
                    trigger_level='S', trigger_price=price, result='SKIPPED', pnl=0.0
                )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'msg': str(e)})
    return JsonResponse({'status': 'invalid method'})


# ════════════════════════════════════════════════════════════════
#  DB Cleanup API — Admin Panel से पुराना data delete करने के लिए
# ════════════════════════════════════════════════════════════════
@csrf_exempt
@admin_only
def db_cleanup_api(request):
    """
    Admin Panel → DB Cleanup section से call होता है।
    किसी भी table से किसी भी date से पुराना data delete करता है।

    POST body:
        table      : "OptionChain" | "SupportResistance" |
                     "TempOptionChain" | "LiveSRData" | "ALL"
        cutoff_date: "YYYY-MM-DD"  — इस date से पहले का सब delete होगा
        optimize   : true/false    — VACUUM/ANALYZE चलाएं?
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "msg": "POST method required"}, status=405)

    try:
        data        = json.loads(request.body)
        table       = data.get("table", "ALL").strip()
        cutoff_str  = data.get("cutoff_date", "")
        run_optimize = data.get("optimize", False)

        # ── Cutoff date validate ──────────────────────────────────
        if not cutoff_str:
            return JsonResponse({"status": "error", "msg": "cutoff_date ज़रूरी है"})

        from datetime import datetime as _dt
        try:
            cutoff_date = _dt.strptime(cutoff_str, "%Y-%m-%d").date()
        except ValueError:
            return JsonResponse({"status": "error", "msg": "Date format YYYY-MM-DD होना चाहिए"})

        cutoff_time = timezone.make_aware(
            _dt.combine(cutoff_date, _dt.min.time())
        )

        # ── Table map ────────────────────────────────────────────
        TABLE_MAP = {
            "OptionChain":       OptionChain,
            "SupportResistance": SupportResistance,
            "TempOptionChain":   TempOptionChain,
            "LiveSRData":        LiveSRData,
            "PaperTrade":        PaperTrade,
            "TradingJournal":    TradingJournal,
            "LtpLevels":         LtpLevels,
        }

        allowed = list(TABLE_MAP.keys()) + ["ALL"]
        if table not in allowed:
            return JsonResponse({"status": "error", "msg": f"Invalid table: {table}"})

        targets = TABLE_MAP if table == "ALL" else {table: TABLE_MAP[table]}

    

        # ── Delete ───────────────────────────────────────────────
        results = {}
        total   = 0
        for name, model in targets.items():
            # हर Table का date field अलग है:
            if name == "PaperTrade":
                deleted, _ = model.objects.filter(trade_date__lt=cutoff_date).delete()
            elif name == "TradingJournal":
                deleted, _ = model.objects.filter(date__lt=cutoff_date).delete()
            elif name == "LtpLevels":
                deleted, _ = model.objects.filter(saved_at__lt=cutoff_time).delete()
            else:
                deleted, _ = model.objects.filter(Time__lt=cutoff_time).delete()
            
            results[name] = deleted
            total += deleted

        # ── Optimize (optional) ──────────────────────────────────
        optimize_msg = ""
        if run_optimize:
            from django.db import connection
            with connection.cursor() as cursor:
                db_engine = connection.vendor  # 'sqlite' या 'postgresql'
                if db_engine == "sqlite":
                    cursor.execute("PRAGMA optimize;")
                    # cursor.execute("VACUUM;")
                    cursor.execute("VACUUM FULL;")
                    optimize_msg = "SQLite VACUUM + optimize चला।"
                elif db_engine == "postgresql":
                    cursor.execute("VACUUM ANALYZE;")
                    optimize_msg = "PostgreSQL VACUUM ANALYZE चला।"

        return JsonResponse({
            "status":       "success",
            "cutoff_date":  cutoff_str,
            "table":        table,
            "total_deleted": total,
            "details":      results,
            "optimize_msg": optimize_msg,
            "msg": f"✅ {total} records deleted from {table} (before {cutoff_str})"
        })

    except Exception as e:
        import traceback
        return JsonResponse({
            "status": "error",
            "msg":    str(e),
            "detail": traceback.format_exc()
        }, status=500)


@admin_only
def db_cleanup_preview_api(request):
    """
    Delete से पहले count दिखाता है — confirmation के लिए।
    GET params: table, cutoff_date
    """
    table      = request.GET.get("table", "ALL")
    cutoff_str = request.GET.get("cutoff_date", "")

    if not cutoff_str:
        return JsonResponse({"status": "error", "msg": "cutoff_date ज़रूरी है"})

    from datetime import datetime as _dt
    try:
        cutoff_date = _dt.strptime(cutoff_str, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse({"status": "error", "msg": "Invalid date format"})

    cutoff_time = timezone.make_aware(_dt.combine(cutoff_date, _dt.min.time()))

    TABLE_MAP = {
        "OptionChain":       OptionChain,
        "SupportResistance": SupportResistance,
        "TempOptionChain":   TempOptionChain,
        "LiveSRData":        LiveSRData,
        "PaperTrade":        PaperTrade,
        "TradingJournal":    TradingJournal,
        "LtpLevels":         LtpLevels,
    }

    targets = TABLE_MAP if table == "ALL" else {table: TABLE_MAP.get(table)}
    if None in targets.values():
        return JsonResponse({"status": "error", "msg": f"Invalid table: {table}"})

    counts = {}
    total  = 0
    for name, model in targets.items():
        # हर Table का date field अलग है:
        if name == "PaperTrade":
            c = model.objects.filter(trade_date__lt=cutoff_date).count()
        elif name == "TradingJournal":
            c = model.objects.filter(date__lt=cutoff_date).count()
        elif name == "LtpLevels":
            c = model.objects.filter(saved_at__lt=cutoff_time).count()
        else:
            c = model.objects.filter(Time__lt=cutoff_time).count()
            
        counts[name] = c
        total += c

    return JsonResponse({
        "status":      "ok",
        "cutoff_date": cutoff_str,
        "table":       table,
        "total":       total,
        "details":     counts,
    })


# ════════════════════════════════════════════════════════════════
#  DB Size API — Database कितनी भरी है यह जानने के लिए
# ════════════════════════════════════════════════════════════════
@admin_only
def db_size_api(request):
    """
    Database की size और हर table का record count दिखाता है।
    Admin Panel → DB Cleanup section में "DB Size देखें" बटन से call होता है।
    SQLite (local) और PostgreSQL (Render) दोनों को handle करता है।
    """
    import os
    from django.db import connection

    try:
        db_engine     = connection.vendor   # 'sqlite' या 'postgresql'
        db_size_bytes = 0
        db_size_mb    = 0.0
        page_info     = {}

        # ── SQLite: file size + limit-based fill calculation ──────────
        if db_engine == 'sqlite':
            db_path = connection.settings_dict.get('NAME', '')
            if db_path and os.path.exists(str(db_path)):
                db_size_bytes = os.path.getsize(str(db_path))
                db_size_mb    = round(db_size_bytes / (1024 * 1024), 2)

            # Frontend से limit_gb लेना, default 10 GB
            try:
                limit_gb = float(request.GET.get('limit_gb', 10.0))
                if limit_gb <= 0: limit_gb = 10.0
            except (ValueError, TypeError):
                limit_gb = 10.0

            limit_mb = limit_gb * 1024.0
            fill_pct = min(round((db_size_mb / limit_mb) * 100, 1), 100.0)
            free_mb  = round(max(0, limit_mb - db_size_mb), 2)

            page_info = {
                "used_mb":  db_size_mb,
                "free_mb":  free_mb,
                "fill_pct": fill_pct,
                "limit_mb": limit_mb,
                "limit_gb": limit_gb,
            }

        # ── PostgreSQL: pg_database_size() ────────────────────────
        elif db_engine == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_database_size(current_database());")
                db_size_bytes = cursor.fetchone()[0] or 0
                db_size_mb    = round(db_size_bytes / (1024 * 1024), 2)

                # Frontend से limit_gb लेना, default 1 GB
                try:
                    limit_gb = float(request.GET.get('limit_gb', 1.0))
                    if limit_gb <= 0: limit_gb = 1.0
                except ValueError:
                    limit_gb = 1.0

                limit_mb = limit_gb * 1024.0
                fill_pct = min(round((db_size_mb / limit_mb) * 100, 1), 100.0)
                free_mb  = round(max(0, limit_mb - db_size_mb), 2)

                page_info = {
                    "used_mb":  db_size_mb,
                    "free_mb":  free_mb,
                    "fill_pct": fill_pct,
                    "limit_mb": limit_mb,
                    "limit_gb": limit_gb,
                }


        # ── हर Table का Record Count + Date Range ──────────────────
        TABLE_MAP = {
            "OptionChain":       OptionChain,
            "SupportResistance": SupportResistance,
            "TempOptionChain":   TempOptionChain,
            "LiveSRData":        LiveSRData,
            "PaperTrade":        PaperTrade,
            "TradingJournal":    TradingJournal,
            "LtpLevels":         LtpLevels,
        }

        # हर table का date field (COUNT+MIN+MAX एक साथ)
        TABLE_DATE_FIELD = {
            "OptionChain":       "Time",
            "SupportResistance": "Time",
            "TempOptionChain":   "Time",
            "LiveSRData":        "Time",
            "PaperTrade":        "trade_date",
            "TradingJournal":    "date",
            "LtpLevels":         "saved_at",
        }

        from django.db.models import Count, Min, Max
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import django

        def fmt_date(d):
            if d is None:
                return None
            if hasattr(d, 'date'):
                d = d.date()
            return d.strftime("%d-%b-%Y")

        def query_table(name, model, date_field):
            """एक table का count + min + max एक ही query में"""
            django.db.close_old_connections()
            try:
                agg = model.objects.aggregate(
                    total=Count('id'),
                    min_date=Min(date_field) if date_field else None,
                    max_date=Max(date_field) if date_field else None,
                )
                cnt = agg.get('total') or 0
                return name, cnt, {
                    "from": fmt_date(agg.get('min_date')),
                    "to":   fmt_date(agg.get('max_date')),
                }
            except Exception:
                return name, 0, {"from": None, "to": None}

        table_counts  = {}
        table_ranges  = {}
        total_records = 0

        # ── सभी tables की queries एक साथ (Parallel) ──────────────
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(query_table, name, model, TABLE_DATE_FIELD.get(name)): name
                for name, model in TABLE_MAP.items()
            }
            for future in as_completed(futures):
                name, cnt, date_range = future.result()
                table_counts[name] = cnt
                table_ranges[name] = date_range
                total_records += cnt

        return JsonResponse({
            "status":        "ok",
            "db_size_mb":    db_size_mb,
            "db_size_bytes": db_size_bytes,
            "total_records": total_records,
            "table_counts":  table_counts,
            "table_ranges":  table_ranges,
            "page_info":     page_info,
            "db_engine":     db_engine,
        })

    except Exception as e:
        import traceback
        return JsonResponse({
            "status": "error",
            "msg":    str(e),
            "detail": traceback.format_exc()
        }, status=500)


# पुराने ट्रेड्स और डैशबोर्ड के लिए व्यू
@login_required
def trade_dashboard(request):
    from django.db.models import Sum, Count, Q
    today = timezone.now().date()

    start_date_str = request.GET.get('start_date')
    end_date_str   = request.GET.get('end_date')
    symbol_filter  = request.GET.get('symbol', 'ALL')
    result_filter  = request.GET.get('result', 'ALL')
    type_filter    = request.GET.get('type', 'ALL')
    case_filter    = request.GET.get('case', 'ALL')
    sort_by        = request.GET.get('sort', 'time_desc').strip().lower()
    preset         = request.GET.get('preset', '').strip().lower()

    # Base queryset
    trades = PaperTrade.objects.exclude(result="SKIPPED")

    # 1. Date Range Handling (with presets)
    start_date = None
    end_date   = None

    if preset == 'today':
        start_date = today
        end_date   = today
    elif preset == 'yesterday':
        start_date = today - timedelta(days=1)
        end_date   = today - timedelta(days=1)
    elif preset == 'week':
        start_date = today - timedelta(days=7)
        end_date   = today
    elif preset == 'month':
        start_date = today - timedelta(days=30)
        end_date   = today
    elif preset == 'oct14':
        start_date = datetime(2026, 10, 14).date()
        end_date   = today
    elif preset == 'all':
        start_date = None
        end_date   = None
    else:
        has_date_param = ('start_date' in request.GET) or ('end_date' in request.GET)
        if has_date_param:
            if start_date_str:
                try:
                    start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
                except ValueError:
                    start_date = None
            if end_date_str:
                try:
                    end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
                except ValueError:
                    end_date = None
        else:
            # First visit default: today
            start_date = today
            end_date   = today

    if start_date and end_date:
        trades = trades.filter(trade_date__range=[start_date, end_date])
    elif start_date:
        trades = trades.filter(trade_date__gte=start_date)
    elif end_date:
        trades = trades.filter(trade_date__lte=end_date)

    # 2. Symbol Filter
    if symbol_filter and symbol_filter != 'ALL':
        trades = trades.filter(symbol=symbol_filter)

    # 3. Result Filter
    if result_filter and result_filter != 'ALL':
        if result_filter == 'TARGET':
            trades = trades.filter(Q(result='TARGET') | (Q(result='MANUAL_EXIT', pnl__gt=0)))
        elif result_filter == 'SL':
            trades = trades.filter(Q(result='SL') | (Q(result='MANUAL_EXIT', pnl__lt=0)))
        else:
            trades = trades.filter(result=result_filter)

    # 4. Trade Type Filter (CALL / PUT)
    if type_filter and type_filter != 'ALL':
        trades = trades.filter(trade_type=type_filter)

    # 5. Case Number Filter
    if case_filter and case_filter != 'ALL':
        try:
            trades = trades.filter(scenario_no=int(case_filter))
        except (ValueError, TypeError):
            pass

    # Aggregate stats
    from django.db.models import Sum, Count, Q
    stats = trades.aggregate(
        total_pnl        = Sum('pnl'),
        total_pnl_rupees = Sum('pnl_rupees'),
        total            = Count('id'),
        wins             = Count('id', filter=Q(result='TARGET') | (Q(result='MANUAL_EXIT', pnl__gt=0))),
        losses           = Count('id', filter=Q(result='SL') | (Q(result='MANUAL_EXIT', pnl__lt=0))),
    )

    total_pnl        = round(stats['total_pnl'] or 0, 2)
    total_pnl_rupees = round(stats['total_pnl_rupees'] or 0, 2)
    total_trades     = stats['total']
    wins             = stats['wins']
    losses           = stats['losses']
    closed_trades    = wins + losses
    win_rate         = round((wins / closed_trades * 100), 1) if closed_trades > 0 else 0

    # Choices for dropdowns
    unique_symbols = (
        PaperTrade.objects
        .exclude(result="SKIPPED")
        .values_list('symbol', flat=True)
        .distinct()
        .order_by('symbol')
    )

    unique_cases = (
        PaperTrade.objects
        .exclude(result="SKIPPED")
        .exclude(scenario_no__isnull=True)
        .values_list('scenario_no', flat=True)
        .distinct()
        .order_by('scenario_no')
    )

    # ── Case-wise Analysis for current filtered set ──
    case_trades = trades.exclude(scenario_no__isnull=True)

    case_target_qs = (
        case_trades.filter(result='TARGET')
        .values('scenario_no')
        .annotate(cnt=Count('id'))
        .order_by('-cnt')
    )
    case_sl_qs = (
        case_trades.filter(result='SL')
        .values('scenario_no')
        .annotate(cnt=Count('id'))
        .order_by('-cnt')
    )

    case_summary_raw = {}
    for row in case_target_qs:
        cn = row['scenario_no']
        case_summary_raw.setdefault(cn, {'scenario_no': cn, 'targets': 0, 'sl': 0})
        case_summary_raw[cn]['targets'] = row['cnt']
    for row in case_sl_qs:
        cn = row['scenario_no']
        case_summary_raw.setdefault(cn, {'scenario_no': cn, 'targets': 0, 'sl': 0})
        case_summary_raw[cn]['sl'] = row['cnt']

    case_summary    = sorted(case_summary_raw.values(), key=lambda x: x['scenario_no'])
    top_target_case = case_target_qs.first()
    top_sl_case     = case_sl_qs.first()

    # ── Sorting Logic ──
    SORT_MAP = {
        'time_desc':   ['-trade_date', '-entry_time'],
        'time_asc':    ['trade_date', 'entry_time'],
        'pnl_desc':    ['-pnl', '-trade_date'],
        'pnl_asc':     ['pnl', '-trade_date'],
        'case_asc':    ['scenario_no', '-trade_date', '-entry_time'],
        'case_desc':   ['-scenario_no', '-trade_date', '-entry_time'],
        'result_asc':  ['result', '-trade_date', '-entry_time'],
        'symbol_asc':  ['symbol', '-trade_date', '-entry_time'],
    }
    order_fields = SORT_MAP.get(sort_by, ['-trade_date', '-entry_time'])
    ordered_trades = trades.order_by(*order_fields)

    return render(request, 'mystock/trade_dashboard.html', {
        'trades'           : ordered_trades,
        'start_date'       : start_date,
        'end_date'         : end_date,
        'selected_symbol'  : symbol_filter or 'ALL',
        'selected_result'  : result_filter or 'ALL',
        'selected_type'    : type_filter or 'ALL',
        'selected_case'    : case_filter or 'ALL',
        'selected_sort'    : sort_by,
        'selected_preset'  : preset,
        'unique_symbols'   : unique_symbols,
        'unique_cases'     : unique_cases,
        'total_pnl'        : total_pnl,
        'total_pnl_rupees' : total_pnl_rupees,
        'total_trades'     : total_trades,
        'wins'             : wins,
        'losses'           : losses,
        'win_rate'         : win_rate,
        'case_summary'     : case_summary,
        'top_target_case'  : top_target_case,
        'top_sl_case'      : top_sl_case,
    })



# यह API डैशबोर्ड से मैन्युअल ट्रेड (PENDING) जोड़ने के लिए है, ताकि आप चार्ट पर लाइन के हिसाब से तुरंत ट्रेड डाल सकें
@login_required
@csrf_exempt
def add_manual_trade_api(request):
    """डैशबोर्ड से मैन्युअल लिमिट ऑर्डर (PENDING) जोड़ने के लिए"""
    if request.method == "POST":
        try:
            data = json.loads(request.body)
            symbol = data.get('symbol', 'NIFTY').upper()
            trade_type = data.get('type', 'CALL').upper()
            price = float(data.get('price', 0))

            # डेटाबेस में PENDING ट्रेड बनाएँ
            PaperTrade.objects.create(
                symbol=symbol, 
                trade_date=timezone.now().date(), 
                trade_type=trade_type,
                trigger_level='MANUAL', # इससे पता चलेगा कि यह आपने डाला है
                trigger_price=price, 
                entry_spot=price, 
                result='PENDING', 
                pnl=0.0
            )
            return JsonResponse({'status': 'success', 'msg': f'{trade_type} Order set at {price}'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'msg': str(e)})
    return JsonResponse({'status': 'invalid method'})
  


# test code 



logger = logging.getLogger(__name__)

# ✅ Fix #5: Magic Numbers को Constants में बदला
# STEP_MAP = {
#     'BANKNIFTY': 100,
#     'SENSEX': 100,
# }
DEFAULT_STEP = 50

MARKET_START = dt_time(9, 15)
MARKET_END   = dt_time(15, 30)


# ✅ Fix #3 & #1: Decimal / None → float safe conversion helper
def _safe_float(value):
    """
    Decimal, int, str, None — किसी भी value को safely float में convert करता है।
    None या invalid होने पर 0.0 return करता है।
    """
    try:
        if value is None:
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _serialize_row(row: dict, time_str: str) -> dict:
    """
    ORM .values() से आई row की हर Decimal/None value को
    JSON-safe (float/str) में convert करता है।
    Time field को string से replace करता है।
    """
    serialized = {}
    for k, v in row.items():
        if k == 'Time':
            serialized[k] = time_str
        elif hasattr(v, '__float__'):   # Decimal, float, int
            serialized[k] = _safe_float(v)
        else:
            serialized[k] = v
    return serialized


@login_required
def market_replay_view(request):
    """सिर्फ HTML पेज रेंडर करेगा"""
    context = {
        'symbols': ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX'],
    }
    return render(request, 'mystock/market_replay.html', context)


_REPLAY_MEM_CACHE = {}
_REPLAY_MEM_ORDER = []


def _calc_reversal_lines_compact(symbol: str, sr_dict: dict, spot: float, compact_chain: list) -> list:
    """Fast compact-row equivalent of get_reversal_lines_for_replay (0 dict allocation)."""
    try:
        if not sr_dict or not compact_chain:
            return []

        step = STEP_MAP.get(symbol, DEFAULT_STEP)
        eff_res, eff_sup = _calc_eff_strikes_from_dict(sr_dict, symbol)
        if eff_res == 0:
            eff_res = spot + step
        if eff_sup == 0:
            eff_sup = spot - step

        global_low = min(eff_res, eff_sup) - step
        global_high = max(eff_res, eff_sup) + step

        lines = []
        seen_ce = set()
        seen_pe = set()

        for r in compact_chain:
            strike = r[0]
            if not (global_low <= strike <= global_high):
                continue
            if strike == eff_res:
                val = r[17]
                if val > 0:
                    lines.append({"price": val, "color": "#ff8c00", "width": 3, "label": f"R {strike:.0f}"})
                    seen_ce.add(val)
            if strike == eff_sup:
                val = r[18]
                if val > 0:
                    lines.append({"price": val, "color": "#00bfff", "width": 3, "label": f"S {strike:.0f}"})
                    seen_pe.add(val)

        for r in compact_chain:
            strike = r[0]
            if not (global_low <= strike <= global_high):
                continue
            if strike != eff_res:
                val = r[17]
                if val > 0 and val >= spot and val not in seen_ce:
                    seen_ce.add(val)
                    lines.append({"price": val, "color": "#f85149", "width": 1, "label": f"CE {strike:.0f}"})
            if strike != eff_sup:
                val = r[18]
                if val > 0 and val < spot and val not in seen_pe:
                    seen_pe.add(val)
                    lines.append({"price": val, "color": "#3fb950", "width": 1, "label": f"P {strike:.0f}"})

        lines.sort(key=lambda x: x["price"], reverse=True)
        return lines
    except Exception:
        return []


@login_required
def market_replay_data_api(request):
    """
    चुनी गई Date का सारा Option Chain और SR Data एक साथ (Fast Compact Bulk)
    Frontend को भेजेगा ताकि JS उसे अपने हिसाब से (Play/Pause) चला सके।
    """
    import zlib
    from django.db import connection

    symbol     = request.GET.get('symbol', 'NIFTY').upper()
    date_str   = request.GET.get('date')
    expiry_str = (request.GET.get('expiry') or '').strip()

    if not date_str:
        return JsonResponse({'error': 'Date is required'}, status=400)

    try:
        selected_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        is_past_date = selected_date < timezone.localdate()
        cache_key = f"replay_bulk_v3_{symbol}_{date_str}_{expiry_str or 'all'}"

        # ⚡ Fast Cache Hit (Memory + Redis) for historical dates
        if is_past_date:
            mem_blob = _REPLAY_MEM_CACHE.get(cache_key)
            if mem_blob:
                return HttpResponse(zlib.decompress(mem_blob), content_type='application/json')
            try:
                redis_blob = caches['default'].get(cache_key)
                if redis_blob:
                    _REPLAY_MEM_CACHE[cache_key] = redis_blob
                    if cache_key not in _REPLAY_MEM_ORDER:
                        _REPLAY_MEM_ORDER.append(cache_key)
                    return HttpResponse(zlib.decompress(redis_blob), content_type='application/json')
            except Exception:
                pass

        day_start = timezone.make_aware(datetime.combine(selected_date, MARKET_START))
        day_end   = timezone.make_aware(datetime.combine(selected_date, MARKET_END))
        ds_utc    = day_start.astimezone(dt_timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        de_utc    = day_end.astimezone(dt_timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

        step = STEP_MAP.get(symbol, DEFAULT_STEP)
        strike_span = step * 18

        # ── 1. Fast Raw Indexed Option Chain Fetch (±18 strikes around spot) ──
        exp_filter_sql = ""
        params = [symbol, ds_utc, de_utc, strike_span, strike_span]

        if expiry_str and expiry_str != 'Other':
            try:
                datetime.strptime(expiry_str, '%Y-%m-%d')
                with connection.cursor() as cur:
                    cur.execute(
                        "SELECT 1 FROM mystock_optionchain WHERE Symbol=%s AND Time>=%s AND Time<=%s AND Expiry_Date=%s LIMIT 1",
                        [symbol, ds_utc, de_utc, expiry_str]
                    )
                    if cur.fetchone():
                        exp_filter_sql = " AND Expiry_Date = %s"
                        params.append(expiry_str)
            except ValueError:
                pass

        sql = f"""
            SELECT Time, Strike_Price, Spot_Price,
                   CE_OI, PE_OI, CE_OI_percent, PE_OI_percent,
                   CE_Volume, PE_Volume, CE_Volume_percent, PE_Volume_percent,
                   CE_COI, PE_COI, CE_COI_percent, PE_COI_percent,
                   CE_LTP, PE_LTP, CE_CLTP, PE_CLTP,
                   Reversl_Ce, Reversl_Pe,
                   CE_IV, PE_IV, CE_Delta, PE_Delta
            FROM mystock_optionchain
            WHERE Symbol = %s AND Time >= %s AND Time <= %s
              AND (Spot_Price IS NULL OR Spot_Price = 0 OR Strike_Price BETWEEN Spot_Price - %s AND Spot_Price + %s)
              {exp_filter_sql}
            ORDER BY Time
        """

        with connection.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        if not rows:
            return JsonResponse(
                {'error': 'इस तारीख का कोई Option Chain डेटा नहीं है।'},
                status=404
            )

        ist_tz = timezone.get_current_timezone()
        grouped_oc = {}
        last_t = None
        last_t_str = ''

        for r in rows:
            t = r[0]
            if t != last_t:
                last_t = t
                if isinstance(t, str):
                    t_dt = datetime.fromisoformat(t)
                else:
                    t_dt = t
                if t_dt.tzinfo is None:
                    t_dt = t_dt.replace(tzinfo=dt_timezone.utc)
                last_t_str = t_dt.astimezone(ist_tz).strftime('%H:%M:%S')

            if last_t_str not in grouped_oc:
                grouped_oc[last_t_str] = {
                    'spot': round(float(r[2] or 0.0), 2),
                    'chain': []
                }

            grouped_oc[last_t_str]['chain'].append([
                float(r[1] or 0.0),
                round(float(r[3] or 0.0), 2), round(float(r[4] or 0.0), 2),
                round(float(r[5] or 0.0), 1), round(float(r[6] or 0.0), 1),
                round(float(r[7] or 0.0), 2), round(float(r[8] or 0.0), 2),
                round(float(r[9] or 0.0), 1), round(float(r[10] or 0.0), 1),
                round(float(r[11] or 0.0), 2), round(float(r[12] or 0.0), 2),
                round(float(r[13] or 0.0), 1), round(float(r[14] or 0.0), 1),
                round(float(r[15] or 0.0), 2), round(float(r[16] or 0.0), 2),
                round(float(r[17] or 0.0), 2), round(float(r[18] or 0.0), 2),
                round(float(r[19] or 0.0), 2), round(float(r[20] or 0.0), 2),
                round(float(r[21] or 0.0), 1), round(float(r[22] or 0.0), 1),
                round(float(r[23] or 0.0), 2), round(float(r[24] or 0.0), 2),
            ])

        # Sort strikes & trim to exact ±15 around spot per tick
        for data in grouped_oc.values():
            ch = data['chain']
            ch.sort(key=lambda x: x[0])
            sp = data['spot']
            if len(ch) > 31 and sp > 0:
                ci = min(range(len(ch)), key=lambda i: abs(ch[i][0] - sp))
                data['chain'] = ch[max(0, ci - 15):min(len(ch), ci + 16)]

        # ── 2. SR Data ───────────────────────────────────────────────────────
        sr_data_qs = LiveSRData.objects.filter(
            Symbol=symbol, Time__gte=day_start, Time__lte=day_end
        ).values(
            'Time', 'resistance_strike', 'resistance_status',
            'supprt_strike', 'supprt_status'
        ).order_by('Time')

        sr_data_by_time = {}
        for row in sr_data_qs:
            t_str = timezone.localtime(row['Time']).strftime('%H:%M:%S')
            sr_data_by_time[t_str] = {
                'Time': t_str,
                'resistance_strike': _safe_float(row['resistance_strike']),
                'resistance_status': row['resistance_status'] or '',
                'supprt_strike': _safe_float(row['supprt_strike']),
                'supprt_status': row['supprt_status'] or '',
            }

        if not sr_data_by_time:
            start_ms = int(day_start.timestamp() * 1000)
            end_ms = int(day_end.timestamp() * 1000)
            mv_qs = market_view.objects.filter(
                underlyingAsset__iexact=symbol,
                ltt_index__range=(start_ms, end_ms)
            ).order_by('ltt_index')
            for mv in mv_qs:
                dt_val = datetime.fromtimestamp(mv.ltt_index / 1000.0, tz=ist_tz)
                t_str = dt_val.strftime('%H:%M:%S')
                sr_data_by_time[t_str] = {
                    'Time': t_str,
                    'resistance_strike': float(mv.resistance_strike or 0),
                    'resistance_status': mv.resistance_status or '',
                    'supprt_strike': float(mv.support_strike or 0),
                    'supprt_status': mv.support_status or '',
                }

        sr_sorted_times = sorted(sr_data_by_time.keys())

        # ── 3. Master Levels ─────────────────────────────────────────────────
        master_levels = get_master_levels(symbol, selected_date, use_cache=True)

        # ── 4. रिवर्सल लाइनें — Forward Fill + per-tick compact lines ────────
        final_timeline  = {}
        sorted_oc_times = sorted(grouped_oc.keys())

        last_known_sr = {}
        sr_ptr        = 0

        for t_str in sorted_oc_times:
            data = grouped_oc[t_str]
            while sr_ptr < len(sr_sorted_times) and sr_sorted_times[sr_ptr] <= t_str:
                last_known_sr = sr_data_by_time[sr_sorted_times[sr_ptr]]
                sr_ptr += 1

            current_lines = _calc_reversal_lines_compact(
                symbol, last_known_sr, data['spot'], data['chain']
            )
            final_timeline[t_str] = {
                'oc':    data,
                'sr':    last_known_sr,
                'lines': current_lines
            }

        # ── 5. Upstox Chart Data ─────────────────────────────────────────────
        instrument_key = get_instrument_key(symbol)
        candles = []
        if instrument_key:
            chart_res = fetch_candle_data(instrument_key, "minutes", "1", date_str, date_str)
            if chart_res and chart_res.get("success"):
                candles = parse_candles(chart_res["data"])

        payload_bytes = json.dumps({
            'success':       True,
            'compact':       True,
            'symbol':        symbol,
            'date':          date_str,
            'master_levels': master_levels,
            'timeline':      sorted_oc_times,
            'timeline_data': final_timeline,
            'candles':       candles
        }, separators=(',', ':')).encode('utf-8')

        if is_past_date:
            try:
                compressed = zlib.compress(payload_bytes, level=5)
                _REPLAY_MEM_CACHE[cache_key] = compressed
                if cache_key not in _REPLAY_MEM_ORDER:
                    _REPLAY_MEM_ORDER.append(cache_key)
                while len(_REPLAY_MEM_ORDER) > 4:
                    old_k = _REPLAY_MEM_ORDER.pop(0)
                    _REPLAY_MEM_CACHE.pop(old_k, None)
                caches['default'].set(cache_key, compressed, timeout=86400)
            except Exception:
                pass

        return HttpResponse(payload_bytes, content_type='application/json')

    except Exception as e:
        logger.exception(
            "market_replay_data_api failed | symbol=%s | date=%s", symbol, date_str
        )
        return JsonResponse({'error': str(e)}, status=500)


def _calc_eff_strikes_from_dict(sr_dict: dict, symbol: str) -> tuple:
    """
    ✅ get_master_levels का lightweight version — DB query नहीं।
    Replay के लिए: हर tick का sr_dict पहले से loaded है।
    trade_logic.py का exact same 25+ condition matrix use करता है।
    """
    step = STEP_MAP.get(symbol, DEFAULT_STEP)

    res_status = str(sr_dict.get('resistance_status', '')).upper()
    sup_status = str(sr_dict.get('supprt_status', '')).upper()
    res_base   = _safe_float(sr_dict.get('resistance_strike'))
    sup_base   = _safe_float(sr_dict.get('supprt_strike'))

    # Number निकालो
    m_res = re.search(r'(\d{4,6})', res_status)
    m_sup = re.search(r'(\d{4,6})', sup_status)
    res_target = float(m_res.group(1)) if m_res else res_base
    sup_target = float(m_sup.group(1)) if m_sup else sup_base

    # ✅ parse_status_type — SHIFTED WTB को WTB से अलग करता है
    def _type(s):
        if "SHIFTED" in s and "WTT" in s: return "SHIFTED WTT"
        if "SHIFTED" in s and "WTB" in s: return "SHIFTED WTB"
        if "WTT" in s:                    return "WTT"
        if "WTB" in s:                    return "WTB"
        if "STRONG" in s:                 return "STRONG"
        return ""

    # res_type = _type(res_status)
    # sup_type = _type(sup_status)
    res_type = parse_status_type(res_status)
    sup_type = parse_status_type(sup_status)

    # ── Resistance (trade_logic.py की exact copy) ──
    # # --------res wtb-------------
    # if res_type == "WTB"            and sup_type == "WTB"           : eff_res = res_target + step # test ok
    # elif res_type == "WTB"          and sup_type == "WTT"           : eff_res = res_base 
    # elif res_type == "WTB"          and sup_type == "STRONG"        : eff_res = res_base - step # test ok
    # elif res_type == "WTB"          and sup_type == "SHIFTED WTB"   : eff_res = res_base + step # test ok
    # elif res_type == "WTB"          and sup_type == "SHIFTED WTT"   : eff_res = res_base # test ok
    # #--------res wtt-------------
    # elif res_type == "WTT"          and sup_type == "WTB"           : eff_res = res_target - step
    # elif res_type == "WTT"          and sup_type == "WTT"           : eff_res = res_target + step
    # elif res_type == "WTT"          and sup_type == "STRONG"        : eff_res = res_target - step
    # elif res_type == "WTT"          and sup_type == "SHIFTED WTB"   : eff_res = res_target + step
    # elif res_type == "WTT"          and sup_type == "SHIFTED WTT"   : eff_res = res_base 
    # #--------res strong-------------
    # elif res_type == "STRONG"       and sup_type == "WTB"           : eff_res = res_base 
    # elif res_type == "STRONG"       and sup_type == "WTT"           : eff_res = res_base + step
    # elif res_type == "STRONG"       and sup_type == "STRONG"        : eff_res = res_base + step
    # elif res_type == "STRONG"       and sup_type == "SHIFTED WTB"   : eff_res = res_base + step
    # elif res_type == "STRONG"       and sup_type == "SHIFTED WTT"   : eff_res = res_base
    # #--------res shifted wtb-------------
    # elif res_type == "SHIFTED WTB" and sup_type == "WTB"            : eff_res = res_base 
    # elif res_type == "SHIFTED WTB" and sup_type == "WTT"            : eff_res = res_base + step
    # elif res_type == "SHIFTED WTB" and sup_type == "STRONG"         : eff_res = res_base + step
    # elif res_type == "SHIFTED WTB" and sup_type == "SHIFTED WTB"    : eff_res = res_base + step
    # elif res_type == "SHIFTED WTB" and sup_type == "SHIFTED WTT"    : eff_res = res_base
    # #--------res shifted wtt-------------
    # elif res_type == "SHIFTED WTT" and sup_type == "WTB"            : eff_res = res_target - step
    # elif res_type == "SHIFTED WTT" and sup_type == "WTT"            : eff_res = res_target
    # elif res_type == "SHIFTED WTT" and sup_type == "STRONG"         : eff_res = res_target 
    # elif res_type == "SHIFTED WTT" and sup_type == "SHIFTED WTB"    : eff_res = res_target - step
    # elif res_type == "SHIFTED WTT" and sup_type == "SHIFTED WTT"    : eff_res = res_base
    # else: eff_res =                                 res_base + step


    # # ── Support (trade_logic.py की exact copy) ──
    #  # --------sup wtb-------------
    # if sup_type == "WTB"            and res_type == "WTB"           : eff_sup = sup_target - step
    # elif sup_type == "WTB"          and res_type == "WTT"           : eff_sup = sup_target 
    # elif sup_type == "WTB"          and res_type == "STRONG"        : eff_sup = sup_target + step # test ok
    # elif sup_type == "WTB"          and res_type == "SHIFTED WTB"   : eff_sup = sup_base
    # elif sup_type == "WTB"          and res_type == "SHIFTED WTT"   : eff_sup = sup_target 
    # #--------sup wtt-------------
    # elif sup_type == "WTT"          and res_type == "WTB"           : eff_sup = sup_base
    # elif sup_type == "WTT"          and res_type == "WTT"           : eff_sup = sup_base 
    # elif sup_type == "WTT"          and res_type == "STRONG"        : eff_sup = sup_base 
    # elif sup_type == "WTT"          and res_type == "SHIFTED WTB"   : eff_sup = sup_base + step
    # elif sup_type == "WTT"          and res_type == "SHIFTED WTT"   : eff_sup = sup_base - step
    # #--------sup strong-------------
    # elif sup_type == "STRONG"       and res_type == "WTB"           : eff_sup = sup_base - step
    # elif sup_type == "STRONG"       and res_type == "WTT"           : eff_sup = sup_base 
    # elif sup_type == "STRONG"       and res_type == "STRONG"        : eff_sup = sup_base - step
    # elif sup_type == "STRONG"       and res_type == "SHIFTED WTB"   : eff_sup = sup_base 
    # elif sup_type == "STRONG"       and res_type == "SHIFTED WTT"   : eff_sup = sup_base - step
    # #--------sup shifted wtb-------------
    # elif sup_type == "SHIFTED WTB"  and res_type == "WTB"           : eff_sup = sup_target 
    # elif sup_type == "SHIFTED WTB"  and res_type == "WTT"           : eff_sup = sup_target + step
    # elif sup_type == "SHIFTED WTB"  and res_type == "STRONG"        : eff_sup = sup_target + step # test ok
    # elif sup_type == "SHIFTED WTB"  and res_type == "SHIFTED WTB"   : eff_sup = sup_base - step
    # elif sup_type == "SHIFTED WTB"  and res_type == "SHIFTED WTT"   : eff_sup = sup_target - step
    # #--------sup shifted wtt-------------
    # elif sup_type == "SHIFTED WTT"  and res_type == "WTB"           : eff_sup = sup_base - step # test ok
    # elif sup_type == "SHIFTED WTT"  and res_type == "WTT"           : eff_sup = sup_base 
    # elif sup_type == "SHIFTED WTT"  and res_type == "STRONG"        : eff_sup = sup_base - step
    # elif sup_type == "SHIFTED WTT"  and res_type == "SHIFTED WTB"   : eff_sup = sup_base 
    # elif sup_type == "SHIFTED WTT"  and res_type == "SHIFTED WTT"   : eff_sup = sup_base - step
    # else:                                          eff_sup = sup_base - step
    eff_res = calculate_eff_res(res_type, sup_type, res_base, res_target, step)
    eff_sup = calculate_eff_sup(sup_type, res_type, sup_base, sup_target, step)

    return eff_res, eff_sup


def get_reversal_lines_for_replay(symbol: str, date_str: str,
                                   sr_dict: dict, oc_list: list) -> list:
    """
    ✅ FIXED: get_master_levels का DB-free version use करता है।
    पुराने simplified (गलत) SHIFTED logic की जगह
    trade_logic.py का exact 25-condition matrix use होता है।
    """
    try:
        if not sr_dict or not oc_list:
            return []

        step = STEP_MAP.get(symbol, DEFAULT_STEP)
        spot = _safe_float(oc_list[0].get('Spot_Price', 0)) if oc_list else 0.0

        # ✅ FIX: सही strike calculation — trade_logic.py की exact copy
        eff_res, eff_sup = _calc_eff_strikes_from_dict(sr_dict, symbol)

        # Fallback
        if eff_res == 0: eff_res = spot + step
        if eff_sup == 0: eff_sup = spot - step

        global_low  = min(eff_res, eff_sup) - step
        global_high = max(eff_res, eff_sup) + step

        lines   = []
        seen_ce = set()
        seen_pe = set()

        # ── FIRST PASS: Master R / S lines ──
        for row in oc_list:
            strike = _safe_float(row.get('Strike_Price', 0))
            if not (global_low <= strike <= global_high):
                continue

            if strike == eff_res:
                val = _safe_float(row.get('Reversl_Ce'))
                if val > 0:
                    lines.append({"price": val, "color": "#ff8c00", "width": 3, "label": f"R {strike:.0f}"})
                    seen_ce.add(val)

            if strike == eff_sup:
                val = _safe_float(row.get('Reversl_Pe'))
                if val > 0:
                    lines.append({"price": val, "color": "#00bfff", "width": 3, "label": f"S {strike:.0f}"})
                    seen_pe.add(val)

        # ── SECOND PASS: बाकी lines ──
        for row in oc_list:
            strike = _safe_float(row.get('Strike_Price', 0))
            if not (global_low <= strike <= global_high):
                continue

            if strike != eff_res:
                val = _safe_float(row.get('Reversl_Ce'))
                if val > 0 and val >= spot and val not in seen_ce:
                    seen_ce.add(val)
                    lines.append({"price": val, "color": "#f85149", "width": 1, "label": f"CE {strike:.0f}"})

            if strike != eff_sup:
                val = _safe_float(row.get('Reversl_Pe'))
                if val > 0 and val < spot and val not in seen_pe:
                    seen_pe.add(val)
                    lines.append({"price": val, "color": "#3fb950", "width": 1, "label": f"P {strike:.0f}"})

        lines.sort(key=lambda x: x["price"], reverse=True)
        return lines

    except Exception:
        logger.exception("get_reversal_lines_for_replay failed | symbol=%s | date=%s", symbol, date_str)
        return []
    




# Trade journal views Start Here



def _form_context(instance=None):
    return {
        "status_choices": TradeStatus.choices,
        "type_choices":   TradeType.choices,
        "level_choices":  TradeLevel.choices,
        "entry":          instance,
    }


# ── LIST  /journal/ ───────────────────────────────────────────
def journal_list(request):
    entries = TradingJournal.objects.all()

    # ── Filters ──
    trade_type         = request.GET.get('trade_type', '')
    trade_level        = request.GET.get('trade_level', '')
    resistance_status  = request.GET.get('resistance_status', '')
    support_status     = request.GET.get('support_status', '')

    if trade_type:
        entries = entries.filter(trade_type=trade_type)
    if trade_level:
        entries = entries.filter(trade_level=trade_level)
    if resistance_status:
        entries = entries.filter(resistance_status=resistance_status)
    if support_status:
        entries = entries.filter(support_status=support_status)

    # ── Stats (always on full DB) ──
    all_entries = TradingJournal.objects.all()

    return render(request, 'journal/journal_list.html', {
        "entries":            entries,
        "status_choices":     TradeStatus.choices,
        "type_choices":       TradeType.choices,
        "level_choices":      TradeLevel.choices,

        # active filter values (for keeping dropdowns selected)
        "filter_type":              trade_type,
        "filter_level":             trade_level,
        "filter_resistance_status": resistance_status,
        "filter_support_status":    support_status,

        # stats
        "total_count": all_entries.count(),
        "call_count":  all_entries.filter(trade_type='call').count(),
        "put_count":   all_entries.filter(trade_type='put').count(),
    })


# ── CREATE  /journal/add/ ─────────────────────────────────────
def journal_create(request):
    if request.method == 'POST':
        try:
            TradingJournal.objects.create(
                resistance_status  = request.POST['resistance_status'],
                resistance_strike  = request.POST['resistance_strike'],
                resistance_strike2 = request.POST.get('resistance_strike2') or None,
                support_status     = request.POST['support_status'],
                support_strike     = request.POST['support_strike'],
                support_strike2    = request.POST.get('support_strike2') or None,
                trade_type         = request.POST['trade_type'],
                trade_level        = request.POST['trade_level'],
                notes              = request.POST.get('notes', ''),
            )
            messages.success(request, "✅ Trade entry save हो गई!")
            return redirect('journal_list')
        except Exception as e:
            messages.error(request, f"❌ Error: {e}")

    return render(request, 'journal/journal_form.html', _form_context())


# ── EDIT  /journal/edit/<pk>/ ─────────────────────────────────
def journal_edit(request, pk):
    entry = get_object_or_404(TradingJournal, pk=pk)

    if request.method == 'POST':
        try:
            entry.resistance_status  = request.POST['resistance_status']
            entry.resistance_strike  = request.POST['resistance_strike']
            entry.resistance_strike2 = request.POST.get('resistance_strike2') or None
            entry.support_status     = request.POST['support_status']
            entry.support_strike     = request.POST['support_strike']
            entry.support_strike2    = request.POST.get('support_strike2') or None
            entry.trade_type         = request.POST['trade_type']
            entry.trade_level        = request.POST['trade_level']
            entry.notes              = request.POST.get('notes', '')
            entry.save()
            messages.success(request, "✅ Trade entry update हो गई!")
            return redirect('journal_list')
        except Exception as e:
            messages.error(request, f"❌ Error: {e}")

    return render(request, 'journal/journal_form.html', _form_context(entry))


# ── DELETE  /journal/delete/<pk>/ ────────────────────────────
def journal_delete(request, pk):
    entry = get_object_or_404(TradingJournal, pk=pk)
    if request.method == 'POST':
        entry.delete()
        messages.success(request, "🗑️ Trade entry delete हो गई।")
        return redirect('journal_list')
    return render(request, 'journal/journal_confirm_delete.html', {"entry": entry})




# Trade journal views End Here


# ════════════════════════════════════════════════════════════════
#  LTP Levels API — बटन क्लिक पर DB में save करने के लिए
#  Formula:
#    ltp_total = CE_LTP (spot से ऊपर वाली strike) + PE_LTP (spot से नीचे वाली strike)
#    R1 = spot + ltp_total    S1 = spot - ltp_total
#    R2 = R1 + ltp_total      S2 = S1 - ltp_total
#    R3 = R2 + ltp_total      S3 = S2 - ltp_total
# ════════════════════════════════════════════════════════════════

@login_required
@csrf_exempt
def save_ltp_levels_api(request):
    """
    POST: Dashboard के बटन से call होता है।
    - Symbol और Spot Price लेता है
    - OptionChain से latest CE/PE LTP निकालता है
    - Levels calculate करके LtpLevels model में save करता है
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "msg": "POST method required"}, status=405)

    try:
        data   = json.loads(request.body)
        symbol = data.get("symbol", "NIFTY").upper()
        spot   = float(data.get("spot", 0))

        if spot <= 0:
            return JsonResponse({"status": "error", "msg": "Spot Price invalid है"}, status=400)

        # Step 1: Strike size determine करें (symbol-specific)
        # STEP_MAP = {'NIFTY': 50, 'BANKNIFTY': 100, 'FINNIFTY': 50, 'MIDCPNIFTY': 25, 'SENSEX': 100}
        step = STEP_MAP.get(symbol, 50)

        # Step 2: CE Strike = spot से ऊपर की nearest strike
        #         PE Strike = spot से नीचे की nearest strike

        import math as _math

        # ── Manual Mode: अगर values directly POST में आई हैं ──
        manual_ce_strike = data.get("ce_strike")
        manual_pe_strike = data.get("pe_strike")
        manual_ce_ltp    = data.get("ce_ltp")
        manual_pe_ltp    = data.get("pe_ltp")

        if manual_ce_strike and manual_pe_strike and manual_ce_ltp and manual_pe_ltp:
            # Manual mode — सीधे values लो
            ce_strike = float(manual_ce_strike)
            pe_strike = float(manual_pe_strike)
            ce_ltp    = float(manual_ce_ltp)
            pe_ltp    = float(manual_pe_ltp)
            expiry    = ""
        else:
            # Auto mode — Strike calculate करो
            ce_strike = _math.ceil(spot / step) * step   # मार्केट से बड़ी (ऊपर)
            pe_strike = _math.floor(spot / step) * step  # मार्केट से छोटी (नीचे)

            # अगर spot exact strike पर है तो CE एक step ऊपर
            if ce_strike == pe_strike:
                ce_strike = pe_strike + step

            # Step 3: Cache (API Data) से लेटेस्ट CE_LTP और PE_LTP निकालें, ना मिले तो DB से
            from django.core.cache import caches

            ce_ltp = pe_ltp = 0.0
            expiry = ""

            # पहले Cache से कोशिश करें
            live_data = caches['default'].get(f'live_nifty_data_{symbol}')

            if live_data:
                for row in live_data:
                    strike = float(row.get('Strike_Price', 0))
                    if strike == ce_strike:
                        ce_ltp = float(row.get('CE_LTP') or 0)
                        expiry = str(row.get('expiry') or "")
                    if strike == pe_strike:
                        pe_ltp = float(row.get('PE_LTP') or 0)

                # Nearest strike fallback: अगर exact strike cache में नहीं, nearest वाली लो
                if ce_ltp <= 0 and live_data:
                    best = min(live_data, key=lambda r: abs(float(r.get('Strike_Price', 0)) - ce_strike))
                    ce_ltp = float(best.get('CE_LTP') or 0)
                    if not expiry:
                        expiry = str(best.get('expiry') or "")
                if pe_ltp <= 0 and live_data:
                    best = min(live_data, key=lambda r: abs(float(r.get('Strike_Price', 0)) - pe_strike))
                    pe_ltp = float(best.get('PE_LTP') or 0)

            # अगर Cache में नहीं मिला, तो DB से fallback
            if ce_ltp <= 0 or pe_ltp <= 0:
                # Exact strike DB query
                ce_row = (
                    OptionChain.objects
                    .filter(Symbol=symbol, Strike_Price=ce_strike)
                    .order_by("-Time")
                    .values("CE_LTP", "Expiry_Date")
                    .first()
                )
                pe_row = (
                    OptionChain.objects
                    .filter(Symbol=symbol, Strike_Price=pe_strike)
                    .order_by("-Time")
                    .values("PE_LTP")
                    .first()
                )

                # Nearest strike DB fallback (अगर exact नहीं मिला)
                if not ce_row or (ce_row and not ce_row.get("CE_LTP")):
                    ce_row = (
                        OptionChain.objects
                        .filter(Symbol=symbol, Strike_Price__gte=ce_strike - step * 2,
                                Strike_Price__lte=ce_strike + step * 2)
                        .order_by("-Time", "Strike_Price")
                        .values("CE_LTP", "Expiry_Date", "Strike_Price")
                        .first()
                    )
                if not pe_row or (pe_row and not pe_row.get("PE_LTP")):
                    pe_row = (
                        OptionChain.objects
                        .filter(Symbol=symbol, Strike_Price__gte=pe_strike - step * 2,
                                Strike_Price__lte=pe_strike + step * 2)
                        .order_by("-Time")
                        .values("PE_LTP", "Strike_Price")
                        .last()
                    )

                if not ce_row and ce_ltp <= 0:
                    return JsonResponse({"status": "error", "msg": f"CE Data नहीं मिला: {symbol} Strike {ce_strike}. मार्केट खुला है और Engine चल रहा है?"}, status=404)
                if not pe_row and pe_ltp <= 0:
                    return JsonResponse({"status": "error", "msg": f"PE Data नहीं मिला: {symbol} Strike {pe_strike}. मार्केट खुला है और Engine चल रहा है?"}, status=404)

                if ce_ltp <= 0 and ce_row:
                    ce_ltp = float(ce_row.get("CE_LTP") or 0)
                    expiry = str(ce_row.get("Expiry_Date") or "")
                if pe_ltp <= 0 and pe_row:
                    pe_ltp = float(pe_row.get("PE_LTP") or 0)

        if ce_ltp <= 0 or pe_ltp <= 0:
            return JsonResponse({
                "status": "error",
                "msg": f"LTP zero है — CE_LTP={ce_ltp}, PE_LTP={pe_ltp}. Engine चल रहा है?"
            }, status=400)


        # Step 4: Calculate levels
        ltp_total = round(ce_ltp + pe_ltp, 2)

        r1 = round(spot + ltp_total, 2)
        r2 = round(r1  + ltp_total, 2)
        r3 = round(r2  + ltp_total, 2)

        s1 = round(spot - ltp_total, 2)
        s2 = round(s1  - ltp_total, 2)
        s3 = round(s2  - ltp_total, 2)

        # Step 5: DB में save करें
        record = LtpLevels.objects.create(
            symbol       = symbol,
            expiry_date  = expiry,
            market_price = spot,
            ce_strike    = ce_strike,
            ce_ltp       = ce_ltp,
            pe_strike    = pe_strike,
            pe_ltp       = pe_ltp,
            ltp_total    = ltp_total,
            r1=r1, r2=r2, r3=r3,
            s1=s1, s2=s2, s3=s3,
        )

        return JsonResponse({
            "status":       "saved",
            "id":           record.id,
            "symbol":       symbol,
            "market_price": spot,
            "ce_strike":    ce_strike,
            "ce_ltp":       ce_ltp,
            "pe_strike":    pe_strike,
            "pe_ltp":       pe_ltp,
            "ltp_total":    ltp_total,
            "r1": r1, "r2": r2, "r3": r3,
            "s1": s1, "s2": s2, "s3": s3,
            "saved_at":     localtime(record.saved_at).strftime("%H:%M:%S"),
        })

    except Exception as e:
        import traceback
        print("save_ltp_levels_api ERROR:", traceback.format_exc())
        return JsonResponse({"status": "error", "msg": str(e)}, status=500)


@login_required
@require_GET
def get_ltp_levels_api(request):
    """
    GET: Saved LTP Levels JSON में देता है।
    Query params:
      symbol     (default=NIFTY)
      limit      (default=20)
      today_only (default=1) — 0 करने पर पिछले 7 दिनों की latest entry मिलेगी
    """
    symbol     = request.GET.get("symbol", "NIFTY").upper()
    limit      = min(int(request.GET.get("limit", 20)), 100)
    today_only = request.GET.get("today_only", "1") != "0"

    qs = LtpLevels.objects.filter(symbol=symbol)

    if today_only:
        today = timezone.now().date()
        qs = qs.filter(saved_at__date=today)
    else:
        # पिछले 7 दिनों में से latest entry
        cutoff = timezone.now() - timedelta(days=7)
        qs = qs.filter(saved_at__gte=cutoff)

    records = qs.order_by("-saved_at")[:limit]

    rows = []
    for r in records:
        rows.append({
            "id":           r.id,
            "saved_at":     localtime(r.saved_at).strftime("%H:%M:%S"),
            "market_price": r.market_price,
            "ce_strike":    r.ce_strike,
            "ce_ltp":       r.ce_ltp,
            "pe_strike":    r.pe_strike,
            "pe_ltp":       r.pe_ltp,
            "ltp_total":    r.ltp_total,
            "r1": r.r1, "r2": r.r2, "r3": r.r3,
            "s1": r.s1, "s2": r.s2, "s3": r.s3,
        })

    return JsonResponse({"status": "ok", "symbol": symbol, "rows": rows})


# ─────────────────────────────────────────────────────────────────────────────
# 9:20 Reversal Base Tracker API
# ─────────────────────────────────────────────────────────────────────────────
# यह API:
#   1. 9:20 के आसपास की Reversal Value को Redis cache में "base" के रूप में store करती है
#   2. Current reversal value vs base से % change calculate करके return करती है
#   3. हर 1 मिनट पर frontend polling करता है
#
# Cache Keys:
#   reversal_base_{symbol}       → {r_val, s_val, captured_at}  (9:20 की base value)
#   reversal_base_locked_{symbol} → True (एक बार set होने के बाद lock)
# ─────────────────────────────────────────────────────────────────────────────

@login_required
def reversal_base_status_api(request):
    """
    9:20 के आसपास की Reversal value को base/reference के रूप में store करें।
    Current value से % change calculate करके return करें।

    Query Params:
        symbol  : NIFTY / BANKNIFTY / FINNIFTY / SENSEX  (default: NIFTY)
        reset   : '1' — base value को force-reset करें
    """
    import math as _math

    symbol      = request.GET.get('symbol', 'NIFTY').upper()
    force_reset = request.GET.get('reset', '0') == '1'

    IST_tz   = pytz.timezone('Asia/Kolkata')
    now_ist  = datetime.now(IST_tz)
    today    = now_ist.date()
    now_time = now_ist.time()

    # ── 1. Master Levels (current R/S reversal values) ────────────────────────
    try:
        master = get_master_levels(symbol, today, use_cache=True)
    except Exception:
        master = None

    current_r = float(master["R"]["entry"] or 0) if master and master.get("R") else 0.0
    current_s = float(master["S"]["entry"] or 0) if master and master.get("S") else 0.0

    # ── 2. Base Cache Keys ────────────────────────────────────────────────────
    base_key   = f"reversal_base_{symbol}_{today}"
    locked_key = f"reversal_base_locked_{symbol}_{today}"

    # Force reset: admin/user manually reset करे
    if force_reset:
        cache.delete(base_key)
        cache.delete(locked_key)

    existing_base = cache.get(base_key)
    is_locked     = cache.get(locked_key)

    # ── 3. Base Value Capture Logic ───────────────────────────────────────────
    # Window: 9:18 से 9:22 के बीच पहली बार valid value मिले → capture करो
    capture_start = dt_time(9, 18)
    capture_end   = dt_time(9, 22)

    should_capture = (
        not is_locked
        and existing_base is None
        and capture_start <= now_time <= capture_end
        and (current_r > 0 or current_s > 0)
    )

    # अगर अभी capture window नहीं है लेकिन base नहीं है, DB से 9:20 का data लेने की कोशिश करें
    if not existing_base and not is_locked and now_time > capture_end:
        try:
            # 9:18 से 9:22 के बीच का पहला valid record DB से लो
            window_start = timezone.make_aware(
                datetime.combine(today, dt_time(9, 18)), IST_tz
            )
            window_end   = timezone.make_aware(
                datetime.combine(today, dt_time(9, 22)), IST_tz
            )
            # eff_res_strike और eff_sup_strike जानने के लिए master levels चाहिए
            if master and master.get("R") and master.get("S"):
                eff_r_strike = float(master["R"].get("strike") or 0)
                eff_s_strike = float(master["S"].get("strike") or 0)

                if eff_r_strike > 0:
                    db_r = (
                        OptionChain.objects
                        .filter(Symbol=symbol, Strike_Price=eff_r_strike,
                                Time__gte=window_start, Time__lte=window_end)
                        .order_by('Time')
                        .values_list('Reversl_Ce', flat=True)
                        .first()
                    )
                    if db_r:
                        current_r = float(db_r)

                if eff_s_strike > 0:
                    db_s = (
                        OptionChain.objects
                        .filter(Symbol=symbol, Strike_Price=eff_s_strike,
                                Time__gte=window_start, Time__lte=window_end)
                        .order_by('Time')
                        .values_list('Reversl_Pe', flat=True)
                        .first()
                    )
                    if db_s:
                        current_s = float(db_s)

            if current_r > 0 or current_s > 0:
                should_capture = True
        except Exception as e:
            print(f"[reversal_base_api] DB fallback error: {e}")

    if should_capture and (current_r > 0 or current_s > 0):
        base_data = {
            "r_base"      : current_r,
            "s_base"      : current_s,
            "captured_at" : now_ist.strftime("%H:%M:%S"),
        }
        # दिन के अंत तक store करो (18:00 IST तक)
        seconds_till_close = max(300, int(
            (datetime.combine(today, dt_time(18, 0)) - datetime.combine(today, now_time))
            .total_seconds()
        ))
        cache.set(base_key,   base_data,  timeout=seconds_till_close)
        cache.set(locked_key, True,        timeout=seconds_till_close)
        existing_base = base_data

    # ── 4. % Change Calculate करें ───────────────────────────────────────────
    def _pct(current, base):
        """base से current का % change, 2 decimal तक rounded"""
        try:
            c = float(current)
            b = float(base)
            if b == 0 or not _math.isfinite(c) or not _math.isfinite(b):
                return None
            return round(((c - b) / b) * 100, 2)
        except (TypeError, ValueError):
            return None

    r_pct = None
    s_pct = None
    r_base_val = None
    s_base_val = None
    captured_at = None

    if existing_base:
        r_base_val  = existing_base.get("r_base", 0)
        s_base_val  = existing_base.get("s_base", 0)
        captured_at = existing_base.get("captured_at", "–")
        r_pct       = _pct(current_r, r_base_val)
        s_pct       = _pct(current_s, s_base_val)

    return JsonResponse({
        "symbol"      : symbol,
        "now"         : now_ist.strftime("%H:%M:%S"),
        "base_locked" : bool(existing_base),
        "captured_at" : captured_at,
        # Base (9:20) values
        "r_base"      : r_base_val,
        "s_base"      : s_base_val,
        # Current live values
        "r_current"   : current_r if current_r > 0 else None,
        "s_current"   : current_s if current_s > 0 else None,
        # % Change from base
        "r_pct"       : r_pct,
        "s_pct"       : s_pct,
    })


# ════════════════════════════════════════════════════════════════════════════
#  Static Reversal API  (LSR / ESR / DSR)
#  Formula (rows sorted by Strike_Price ascending):
#    rev_up[i]   = (PE_LTP[i]   - CE_LTP[i+1]) + spot
#    rev_down[i] = (PE_LTP[i-1] - CE_LTP[i])   + spot
#  Types:
#    LSR = Live  — Cache से (market hours)
#    ESR = Expiry — OptionChain DB, Expiry_Date filter
#    DSR = Date   — OptionChain DB, Time__date filter
# ════════════════════════════════════════════════════════════════════════════

def _calc_reversal_levels(rows_dicts, spot):
    """
    rows_dicts: list of dicts with 'Strike_Price', 'CE_LTP', 'PE_LTP'
    spot: float
    Returns list of level dicts.
    """
    rows = sorted(rows_dicts, key=lambda r: float(r.get('Strike_Price', 0)))
    n = len(rows)
    levels = []
    for i, row in enumerate(rows):
        strike      = float(row.get('Strike_Price', 0))
        pe_ltp_i    = float(row.get('PE_LTP') or 0)
        ce_ltp_i    = float(row.get('CE_LTP') or 0)
        ce_ltp_next = float(rows[i+1].get('CE_LTP') or 0) if i+1 < n else None
        pe_ltp_prev = float(rows[i-1].get('PE_LTP') or 0) if i > 0 else None

        rev_up   = round((pe_ltp_i   - ce_ltp_next) + spot, 2) if ce_ltp_next  is not None else None
        rev_down = round((pe_ltp_prev - ce_ltp_i)   + spot, 2) if pe_ltp_prev  is not None else None

        levels.append({
            "strike"   : strike,
            "ce_ltp"   : ce_ltp_i,
            "pe_ltp"   : pe_ltp_i,
            "rev_up"   : rev_up,
            "rev_down" : rev_down,
        })
    return levels


@login_required
@csrf_exempt
def save_static_reversal_api(request):
    """
    POST body:
      symbol       (default "NIFTY")
      type         "LSR" | "ESR" | "DSR"  (default "LSR")
      expiry_date  YYYY-MM-DD  (ESR के लिए)
      date         YYYY-MM-DD  (DSR के लिए)
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "msg": "POST required"}, status=405)
    try:
        body         = json.loads(request.body)
        symbol       = body.get("symbol", "NIFTY").upper()
        rtype        = body.get("type", "LSR").upper()
        filter_value = ""

        # ── सभी Types के लिए Live Cache से डेटा लें (Fast Save) ──────────
        live_data = caches['default'].get(f'live_nifty_data_{symbol}')
        if not live_data:
            return JsonResponse({"status": "error",
                "msg": f"Cache में {symbol} का live data नहीं मिला।"}, status=404)
        
        # ── Filter Value set करें ───────────────────────────────────────
        if rtype == "ESR":
            expiry_date = str(live_data[0].get("expiry", ""))
            if not expiry_date:
                return JsonResponse({"status": "error", "msg": "Live Data में Expiry Date नहीं मिली"}, status=400)
            filter_value = expiry_date
        elif rtype == "DSR":
            time_val = str(live_data[0].get("Time", ""))
            # Extract date part (YYYY-MM-DD)
            sel_date = time_val.split("T")[0].split(" ")[0] if time_val else ""
            if not sel_date or len(sel_date) < 10:
                sel_date = timezone.now().date().strftime("%Y-%m-%d")
            filter_value = sel_date
        elif rtype != "LSR":
            return JsonResponse({"status": "error", "msg": f"Unknown type: {rtype}"}, status=400)
        
        spot = float(caches['default'].get(f'live_nifty_spot_{symbol}') or 0)
        if spot <= 0 and live_data:
            spot = float(live_data[0].get('Spot_Price', 0))
        if spot <= 0:
            return JsonResponse({"status": "error", "msg": "Spot Price नहीं मिला"}, status=400)
            
        rows_dicts = [
            {"Strike_Price": r.get("Strike_Price"), "CE_LTP": r.get("CE_LTP"), "PE_LTP": r.get("PE_LTP")}
            for r in live_data
        ]

        # ── Formula ──────────────────────────────────────────────────
        levels = _calc_reversal_levels(rows_dicts, spot)

        # ── DB में save (replace) ────────────────────────────────────
        obj, created = StaticReversal.objects.update_or_create(
            symbol=symbol,
            reversal_type=rtype,
            filter_value=filter_value,
            defaults={"spot_price": spot, "levels_json": levels},
        )

        return JsonResponse({
            "status"       : "saved",
            "symbol"       : symbol,
            "type"         : rtype,
            "filter_value" : filter_value,
            "spot"         : spot,
            "rows_count"   : len(levels),
            "saved_at"     : localtime(obj.saved_at).strftime("%d-%b %H:%M:%S"),
            "created"      : created,
        })

    except Exception as e:
        import traceback as _tb
        return JsonResponse({"status": "error", "msg": str(e), "trace": _tb.format_exc()}, status=500)


@require_GET
def get_static_reversal_api(request):
    """
    GET params:
      symbol       (default NIFTY)
      type         LSR | ESR | DSR  (default LSR)
      filter_value expiry/date string (ESR/DSR के लिए)
    """
    symbol       = request.GET.get("symbol", "NIFTY").upper()
    rtype        = request.GET.get("type", "LSR").upper()
    filter_value = request.GET.get("filter_value", "")

    try:
        if filter_value:
            obj = StaticReversal.objects.get(
                symbol=symbol, reversal_type=rtype, filter_value=filter_value
            )
        else:
            obj = StaticReversal.objects.filter(
                symbol=symbol, reversal_type=rtype
            ).latest('saved_at')
    except StaticReversal.DoesNotExist:
        return JsonResponse({"status": "ok", "symbol": symbol, "type": rtype, "data": None})

    return JsonResponse({
        "status"       : "ok",
        "symbol"       : symbol,
        "type"         : rtype,
        "filter_value" : filter_value,
        "spot"         : obj.spot_price,
        "saved_at"     : localtime(obj.saved_at).strftime("%d-%b %H:%M:%S"),
        "levels"       : obj.levels_json,
    })

@require_GET
def get_sr_filters_api(request):
    """
    GET: Admin panel के लिए available expiry dates और dates देता है।
    Params: symbol (default NIFTY)
    """
    symbol = request.GET.get("symbol", "NIFTY").upper()
    today = timezone.now().date()
    thirty_days_ago = timezone.now() - timedelta(days=30)

    # 1. Optimized Expiry Dates (sirf last 30 days ke data me distinct dhundho)
    expiries = list(
        OptionChain.objects
        .filter(Symbol=symbol, Time__gte=thirty_days_ago, Expiry_Date__isnull=False)
        .values_list('Expiry_Date', flat=True)
        .distinct()
        .order_by('Expiry_Date')
    )

    # 2. Optimized Dates (Index scan instead of full table distinct)
    dates = []
    # pichle 60 din check karenge to get ~30 trading days
    for i in range(60):
        d = today - timedelta(days=i)
        start_dt = datetime.combine(d, dt_time.min)
        end_dt = datetime.combine(d, dt_time.max)
        if OptionChain.objects.filter(Symbol=symbol, Time__range=(start_dt, end_dt)).exists():
            dates.append(str(d))
            if len(dates) >= 30:
                break

    return JsonResponse({
        "expiry_dates": [str(e) for e in expiries if e],
        "dates"       : dates,
    })


# ══════════════════════════════════════════════════════════════
# 📰 UPSTOX NEWS API — Page + Proxy
# ══════════════════════════════════════════════════════════════

@login_required(login_url='/accounts/login/')
def news_page(request):
    """Upstox News Page — सुंदर dark-themed news feed."""
    return render(request, 'mystock/news.html')


@login_required(login_url='/accounts/login/')
@require_GET
def news_api(request):
    """
    Upstox News API का Django-side proxy।
    Frontend से request आती है → यह view Upstox API को call करता है
    और response वापस भेजता है।
    Query params: category, instrument_keys, page_number, page_size
    """
    UPSTOX_NEWS_URL = 'https://api.upstox.com/v2/news'

    category        = request.GET.get('category', 'instrument_keys')
    instrument_keys = request.GET.get('instrument_keys', '')
    page_number     = request.GET.get('page_number', '1')
    page_size       = request.GET.get('page_size', '20')

    # Validate category
    allowed_categories = ('instrument_keys', 'positions', 'holdings')
    if category not in allowed_categories:
        return JsonResponse({'status': 'error', 'message': f'Invalid category: {category}'}, status=400)

    # Build params for Upstox
    params = {
        'category': category,
        'page_number': page_number,
        'page_size': page_size,
    }
    if category == 'instrument_keys':
        if not instrument_keys:
            return JsonResponse({'status': 'error', 'message': 'instrument_keys is required for this category.'}, status=400)
        params['instrument_keys'] = instrument_keys

    headers = {
        'Accept': 'application/json',
        'Authorization': f'Bearer {access_token}',
    }

    try:
        resp = requests.get(UPSTOX_NEWS_URL, params=params, headers=headers, timeout=15)
        data = resp.json()

        if not resp.ok:
            return JsonResponse({
                'status': 'error',
                'message': data.get('errors', [{}])[0].get('message', 'Upstox API error') if isinstance(data.get('errors'), list) else str(data),
            }, status=resp.status_code)

        return JsonResponse(data)

    except requests.exceptions.Timeout:
        return JsonResponse({'status': 'error', 'message': 'Upstox API timeout — कृपया दोबारा try करें।'}, status=504)
    except requests.exceptions.ConnectionError:
        return JsonResponse({'status': 'error', 'message': 'Network error — Upstox API से connect नहीं हो पाया।'}, status=503)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


# ── Auto LTP Calculator API  (100% Cache — No DB) ────────────────────────────
@require_GET
def auto_ltp_reversal_api(request):
    """
    पूरी तरह cache से data लेता है — DB पर कोई query नहीं।
    - base_strike: जिस ऑप्शन पर क्लिक किया गया है (जिसका LTP कैलकुलेट करना है)
    - strike (target_strike): जो इनपुट बॉक्स में डाला गया है (जिसका reversal लेना है)
    """
    symbol   = request.GET.get('symbol', 'NIFTY').upper()
    opt_type = request.GET.get('opt_type', 'CE').upper()
    try:
        target_strike = float(request.GET.get('strike', 0))
        base_strike   = float(request.GET.get('base_strike', target_strike))
    except (ValueError, TypeError):
        return JsonResponse({'status': 'error', 'message': 'Invalid strike price'}, status=400)

    if target_strike <= 0:
        return JsonResponse({'status': 'error', 'message': 'Strike price 0 से बड़ा होना चाहिए'}, status=400)

    # ── Cache से पूरी chain लो ───────────────────────────────────────
    live_data = caches['default'].get(f'live_nifty_data_{symbol}')
    spot      = caches['default'].get(f'live_nifty_spot_{symbol}')

    if not live_data:
        latest_rec = OptionChain.objects.filter(Symbol__iexact=symbol).order_by('-id').first()
        if latest_rec:
            from datetime import timedelta
            t_win = timedelta(seconds=3)
            qs = OptionChain.objects.filter(
                Symbol__iexact=symbol,
                Time__range=(latest_rec.Time - t_win, latest_rec.Time + t_win)
            ).values()
            live_data = list(qs)
            spot = latest_rec.Spot_Price
        else:
            return JsonResponse({'status': 'error', 'message': 'Live data उपलब्ध नहीं है'}, status=503)

    spot = float(spot or 0)

    adj_col = 'Reversl_Pe' if opt_type == 'CE' else 'Reversl_Ce'
    ltp_key = 'CE_LTP'     if opt_type == 'CE' else 'PE_LTP'
    dlt_key = 'CE_Delta'   if opt_type == 'CE' else 'PE_Delta'

    try:
        chain = sorted(live_data, key=lambda r: float(r.get('Strike_Price', 0)))
    except Exception:
        chain = live_data

    # ── Base row (जिसका LTP निकालना है) और Target row (जिसका Reversal लेना है) 
    base_row = next((r for r in chain if float(r.get('Strike_Price', -1)) == base_strike), None)
    target_row = next((r for r in chain if float(r.get('Strike_Price', -1)) == target_strike), None)

    if not base_row:
        return JsonResponse({'status': 'error', 'message': f'Base Strike {base_strike} cache में नहीं मिली'}, status=404)
    if not target_row:
        return JsonResponse({'status': 'error', 'message': f'Target Strike {target_strike} cache में नहीं मिली'}, status=404)

    # Base LTP & Delta
    cur_ltp   = float(base_row.get(ltp_key) or 0)
    cur_delta = float(base_row.get(dlt_key) or 0)

    def est_ltp(rev):
        if not rev or not spot:
            return None
        try:
            r_val = float(rev)
            if math.isnan(r_val) or math.isinf(r_val):
                return None
            val = cur_ltp + (r_val - spot) * cur_delta
            return round(max(val, 0.05), 2)
        except (ValueError, TypeError):
            return None

    reversal    = target_row.get(adj_col)
    try:
        target_spot = float(reversal) if reversal else None
    except (ValueError, TypeError):
        target_spot = None
    estimated   = est_ltp(reversal)

    # ── Adjacent strikes (Target strike के आस-पास) ───────────────────
    strikes_list = [float(r.get('Strike_Price', 0)) for r in chain]
    try:
        tgt_idx = strikes_list.index(target_strike)
    except ValueError:
        tgt_idx = None

    lower_row = chain[tgt_idx - 1] if tgt_idx is not None and tgt_idx > 0                  else None
    upper_row = chain[tgt_idx + 1] if tgt_idx is not None and tgt_idx < len(chain) - 1     else None

    def row_info(row):
        if not row:
            return None, None, None
        try:
            sp = float(row.get('Strike_Price', 0))
        except (ValueError, TypeError):
            sp = 0
        rv  = row.get(adj_col)
        ltp = est_ltp(rv)
        try:
            rv_float = round(float(rv), 2) if rv else None
        except (ValueError, TypeError):
            rv_float = None
        return sp, rv_float, ltp

    lower_strike, lower_rev, lower_ltp = row_info(lower_row)
    upper_strike, upper_rev, upper_ltp = row_info(upper_row)

    # CE: lower → SL,  upper → Target  |  PE: lower → Target, upper → SL
    if opt_type == 'CE':
        sl_strike,  sl_rev,  sl_ltp  = lower_strike, lower_rev, lower_ltp
        tgt_strike, tgt_rev, tgt_ltp = upper_strike, upper_rev, upper_ltp
    else:
        tgt_strike, tgt_rev, tgt_ltp = lower_strike, lower_rev, lower_ltp
        sl_strike,  sl_rev,  sl_ltp  = upper_strike, upper_rev, upper_ltp

    return JsonResponse({
        'status':        'ok',
        'strike':        target_strike,
        'base_strike':   base_strike,
        'spot':          round(spot, 2),
        'opt_type':      opt_type,
        # Target strike
        'reversal':      round(float(reversal), 2) if reversal else None,
        'target_spot':   round(target_spot, 2)     if target_spot else None,
        'current_ltp':   round(cur_ltp, 2),
        'estimated_ltp': estimated,
        # SL
        'sl_strike':     sl_strike,
        'sl_reversal':   sl_rev,
        'sl_ltp':        sl_ltp,
        # Target
        'tgt_strike':    tgt_strike,
        'tgt_reversal':  tgt_rev,
        'tgt_ltp':       tgt_ltp,
    })

