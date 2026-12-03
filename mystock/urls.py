from django.urls import path
from django.http import JsonResponse
from django.db.models.functions import TruncDate
from . import views, seed_voice
from . import replay_views

import datetime

# ✅ Health Check View — Render को alive रखने के लिए
def health_check(request):
    return JsonResponse({
        "status": "ok",
        "time": datetime.datetime.now().isoformat(),
        "server": "optchain"
    })


urlpatterns = [
    # 🟢 Keep-Alive URL — UptimeRobot / Render Cron इसे ping करेगा
    path('health/', health_check, name='health_check'),

    path('', views.option_chain_dashboard, name='dashboard'),
    # Admin panel और API endpoints
    path('admin-panel/', views.admin_panel_view,  name='admin_panel'),
    path('api/admin-status/', views.admin_status_api, name='admin_status_api'),
    path('api/update-bot-settings/', views.update_bot_settings_api, name='update_bot_settings_api'),
    path('api/close-all-trades/', views.close_all_open_trades_api, name='close_all_open_trades_api'),
    path('api/db-cleanup/',       views.db_cleanup_api,            name='db_cleanup_api'),
    path('api/db-cleanup-preview/', views.db_cleanup_preview_api,  name='db_cleanup_preview_api'),
    path('api/db-size/',            views.db_size_api,             name='db_size_api'),
    
    # ── Git Release ──────────────────────────────────────────────
    path('git-release/',              views.git_release_page,         name='git_release_page'),
    path('api/git-release/',          views.git_release_api,          name='git_release_api'),
    path('api/git-current-version/',  views.git_current_version_api,  name='git_current_version_api'),
    path('api/git-staged-files/',     views.git_staged_files_api,     name='git_staged_files_api'),
    
    path('admin-panel/users/', views.user_approval_list, name='user_approval_list'),

    path('admin-panel/users/toggle/<int:user_id>/', views.toggle_user_status, name='toggle_user_status'),

    # एडमिन: यूज़र का पासवर्ड डिफ़ॉल्ट (12345) पर रिसेट करे
    path('admin-panel/users/reset-password/<int:user_id>/', views.admin_reset_password, name='admin_reset_password'),

    # यूज़र: अपना पासवर्ड बदले (पुराना पासवर्ड ज़रूरी)
    path('change-password/', views.change_password, name='change_password'),

    # यह लाइन जोड़ें ताकि Django हमारे कस्टम लॉगिन व्यू को कॉल करे
    path('accounts/login/', views.login_view, name='login'), 
    path('inactive-account/', views.inactive_account_view, name='inactive_account'),
    
    # रजिस्टर का URL (अगर आपने पहले जोड़ लिया है तो ठीक है)
    path('register/', views.register_user, name='register_user'),

    # लूप्स को चालू/बंद करने वाला URL (जैसे: /toggle/nifty_loop/)
    path('toggle/<str:loop_name>/', views.toggle_sync, name='toggle_sync'),
    path('table-update-url/', views.table_update_api, name='table_update_api'),
    path('stock-dashboard/', views.all_stocks_dashboard, name='stock_dashboard'),
    path('search-dashboard/', views.stock_search_view, name='search_dashboard'),
    path('update-expiries/', views.trigger_expiry_update, name='update_expiries'),

    path('chart/view/oi/', views.render_chart_page, name='chart_page_oi'), # HTML पेज
    path('api/oi-data/', views.specific_strike_oi_data, name='oi_data_api'), # JSON डेटा
    # COI
    path('chart/view/coi/', views.render_chart_page_coi, name='chart_page_coi'), # HTML पेज
    path('api/coi-data/', views.specific_strike_coi_data, name='coi_data_api'), # JSON डेटा
    # LTP
    path('chart/view/ltp/', views.render_chart_page_ltp, name='chart_page_ltp'), # HTML पेज
    path('api/ltp-data/', views.specific_strike_ltp_data, name='ltp_data_api'), # JSON डेटा

    # path('reversal-chart/', views.reversal_chart_view, name='reversal_chart'),


    path('api/resistance/', views.resistance_live_api, name='resistance_live_api'),
    path('api/reversal-base/', views.reversal_base_status_api, name='reversal_base_status_api'),
    path('resistance/', views.resistance_dashboard, name='resistance_dashboard'),
    path('sr-data/', views.support_resistance_view, name='sr_data'),

    # ── Market Replay ────────────────────────────────────────
    # path('replay/', replay_views.market_replay_view, name='market_replay'),
    # test code 
    path('market-replay/', views.market_replay_view, name='market_replay'),
    path('api/market-replay-data/', views.market_replay_data_api, name='market_replay_data_api'),

    # AJAX endpoints
    path('api/replay/dates/',      replay_views.get_replay_dates,      name='api_replay_dates'),
    path('api/replay/timestamps/', replay_views.get_replay_timestamps,  name='api_replay_timestamps'),
    path('api/replay/tick/',       replay_views.get_replay_tick,        name='api_replay_tick'),
    path('api/replay/bulk/',       replay_views.get_replay_bulk, name='api_replay_bulk'),

    path("chart/",         views.chart_view,   name="chart"),        # मुख्य chart page
    path("api/candle/",    views.candle_api,    name="candle_api"),   # AJAX JSON data
    path("api/option-candle/", views.option_candle_api, name="option_candle_api"),  # 🟢 Option Contract Candle API (Upstox)
    path("api/fast-option-ltp/", views.fast_option_ltp_api, name="fast_option_ltp_api"),  # ⚡ 0-DB Fast Live Option LTP (Cache)
    path("api/reversal-lines/", views.reversal_lines_api, name="reversal_lines_api"),  # 🔴 Live Reversal Lines only
    path("api/symbols/",   views.symbol_search, name="symbol_search"),# Autocomplete

    path('dashboard-chart/', views.dashboard_chart_view, name='dashboard_chart'),
    path('synced-chart/', views.synced_chart_view, name='synced_chart'),

    # लाइव पेपर ट्रेड्स देखने के लिए नया URL:
    path('live-trades/', views.live_trades_view, name='live_trades'),
    path('api/dashboard-data/', views.dashboard_data_api, name='dashboard_data_api'),

    # 👇 यह Skip Trade URL जोड़ें
    path('api/skip-trade/', views.skip_trade_api, name='skip_trade_api'),
    # 👇 यह Add Manual Trade URL जोड़ें
    path('api/add-manual/', views.add_manual_trade_api, name='add_manual_trade'),
    # पुराने ट्रैड डेसबोर्ड के url 
    path('trade-journal/', views.trade_dashboard, name='trade_journal'),



    # Trade journal backtest ricord के लिए URLs
    path('journal/',                    views.journal_list,   name='journal_list'),
    path('journal/add/',                views.journal_create, name='journal_create'),
    path('journal/edit/<int:pk>/',      views.journal_edit,   name='journal_edit'),
    path('journal/delete/<int:pk>/',    views.journal_delete, name='journal_delete'),



    # ── Voice Command Player ──────────────────────────────
    path('monika', seed_voice.index, name='calling'),
    path('api/get-user-name/', seed_voice.get_user_name_api, name='get_user_name'),
    path('api/voice-chat/', seed_voice.voice_chat_api, name='voice_chat_api'),
    path('api/voice-chat/stream/', seed_voice.voice_chat_stream, name='voice_chat_stream'),  # 🚀 SSE Streaming

    # ── LTP Levels (बटन क्लिक पर DB में save) ──────────────────
    path('api/save-ltp-levels/',  views.save_ltp_levels_api, name='save_ltp_levels'),
    path('api/get-ltp-levels/',   views.get_ltp_levels_api,  name='get_ltp_levels'),

    # ── Static Reversal (बटन क्लिक पर calculate + DB save) ──────
    path('api/save-static-reversal/', views.save_static_reversal_api, name='save_static_reversal'),
    path('api/get-static-reversal/',  views.get_static_reversal_api,  name='get_static_reversal'),
    path('api/get-sr-filters/',       views.get_sr_filters_api,       name='get_sr_filters'),

    # ── 📰 Upstox News ────────────────────────────────────────────
    path('news/',          views.news_page, name='news_page'),   # HTML पेज
    path('api/news/',      views.news_api,  name='news_api'),    # Proxy API

    # ── Auto LTP Calculator ──────────────────────────────────────
    path('api/auto-ltp-reversal/', views.auto_ltp_reversal_api, name='auto_ltp_reversal_api'),
]