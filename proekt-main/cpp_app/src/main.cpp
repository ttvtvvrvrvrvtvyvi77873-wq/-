/**
 * Cerberus Control Plane v5.0 — Нативное C++17 приложение администратора (`cpp_app/src/main.cpp`).
 * ===================================================================================================
 *
 * Архитектура v5.0 (Разделение плоскости управления и плоскости данных / Control Plane vs Data Plane):
 * - Работает СТРОГО локально на сервере (никогда не торчит в интернет!).
 * - Нативная поддержка Per-Monitor DPI V2 (без мыла на 2K 150% и 4K 200%) + двойная буферизация GDI+.
 * - 6 встроенных экранов управления внутри одного окна:
 *     [0] Главная / Живая камера FaceID + 1-кнопочный рубильник Веб-сервера (Data Plane) + CPU/RAM
 *     [1] База людей (реальные фото 192×192, Внутри/Ушёл, добавление с камеры или из файла)
 *     [2] Журнал проходов и Аудит-лог (Все / Зашли / Ушли / Неизвестные / Аудит-лог + Excel CSV)
 *     [3] Аккаунты сайта RBAC (подтверждение заявок с назначением роли: Начальник/Охранник/Сотрудник/Персонал)
 *     [4] Камеры и зоны (добавление, удаление, выбор активной камеры)
 *     [5] Система, Секреты 152-ФЗ и Облачная БД (Yandex Cloud YDB РФ / PostgreSQL / SQLite, AES/HMAC, Бэкап)
 */

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "config_store.hpp"
#include "json_mini.hpp"
#include "python_bridge.hpp"
#include "theme.hpp"

#ifdef _WIN32

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <windowsx.h>
#include <objidl.h>
#include <ole2.h>
#include <gdiplus.h>
#include <commdlg.h>
#include <dwmapi.h>
#include <shellapi.h>

#ifndef WM_DPICHANGED
#define WM_DPICHANGED 0x02E0
#endif

namespace {

using namespace cerberus;

constexpr UINT WM_APP_WORKER_EVENT = WM_APP + 10;
constexpr UINT_PTR TIMER_TOAST_ID = 1;
constexpr UINT_PTR TIMER_HEALTH_ID = 2;

void enable_high_dpi_awareness() {
    // 1. Per-Monitor V2 (Windows 10 1703+ / Windows 11): полностью отключает мыльное растягивание DWM на 2K/4K 125%–200%!
    if (HMODULE u32 = GetModuleHandleW(L"user32.dll")) {
        using SetDpiCtxFn = BOOL(WINAPI*)(void*);
        if (auto fn = reinterpret_cast<SetDpiCtxFn>(GetProcAddress(u32, "SetProcessDpiAwarenessContext"))) {
            if (fn(reinterpret_cast<void*>(static_cast<intptr_t>(-4)))) return;  // PER_MONITOR_AWARE_V2
            if (fn(reinterpret_cast<void*>(static_cast<intptr_t>(-3)))) return;  // PER_MONITOR_AWARE
        }
    }
    // 2. Fallback: Windows 8.1+ Shcore Per-Monitor DPI Aware
    if (HMODULE shcore = LoadLibraryW(L"shcore.dll")) {
        using SetDpiAwareFn = HRESULT(WINAPI*)(int);
        if (auto fn = reinterpret_cast<SetDpiAwareFn>(GetProcAddress(shcore, "SetProcessDpiAwareness"))) {
            fn(2);
            FreeLibrary(shcore);
            return;
        }
        FreeLibrary(shcore);
    }
    // 3. Fallback: Vista+ System DPI Aware
    SetProcessDPIAware();
}

UINT query_window_dpi(HWND hwnd) {
    if (HMODULE u32 = GetModuleHandleW(L"user32.dll")) {
        if (hwnd) {
            using GetDpiForWinFn = UINT(WINAPI*)(HWND);
            if (auto fn = reinterpret_cast<GetDpiForWinFn>(GetProcAddress(u32, "GetDpiForWindow"))) {
                const UINT d = fn(hwnd);
                if (d >= 72 && d <= 480) return d;
            }
        }
        using GetDpiForSysFn = UINT(WINAPI*)();
        if (auto fn = reinterpret_cast<GetDpiForSysFn>(GetProcAddress(u32, "GetDpiForSystem"))) {
            const UINT d = fn();
            if (d >= 72 && d <= 480) return d;
        }
    }
    HDC hdc = GetDC(hwnd);
    const UINT dpi = hdc ? static_cast<UINT>(GetDeviceCaps(hdc, LOGPIXELSX)) : 96u;
    if (hdc) ReleaseDC(hwnd, hdc);
    return (dpi >= 72 && dpi <= 480) ? dpi : 96u;
}

enum class PageId : int {
    Home = 0,
    People = 1,
    Journal = 2,
    Accounts = 3,
    Cameras = 4,
    System = 5,
};

struct PersonItem {
    int id = 0;
    std::string name;
    std::string group;
    bool active = true;
    int photo_count = 0;
    std::string photo_path;
    std::string added_at;
    std::string last_seen;
    bool is_inside = false;
    std::string last_action;
};

struct JournalItem {
    int id = 0;
    std::string name;
    std::string group;
    std::string date;
    std::string time;
    std::string status;
    int confidence_pct = 0;
    int latency_ms = 0;
    std::string camera_id;
    std::string camera_label;
    std::string photo_path;
};

struct AccountItem {
    int id = 0;
    std::string name;
    std::string email;
    std::string role;
    std::string role_label;
    std::string account_status;  // pending | approved | blocked | declined
    std::string requested_role;
    std::string requested_role_label;
    std::vector<std::string> requested_permissions;
    std::string linked_person_name;
    std::string department;
};

struct CameraItem {
    int id = 0;
    std::string name;
    std::string zone;
    std::string source;
    bool active = true;
    bool running = false;
    bool connecting = false;
    int threshold_pct = 68;
    int fps = 10;
    std::string resolution = "1280x720";
};

struct AuditItem {
    int id = 0;
    std::string actor;
    std::string action;
    std::string created_at;
    std::string badge_type;
};

struct VaultInfo {
    std::string db_backend = "sqlite";
    std::string database_url_masked;
    std::string ydb_endpoint = "grpcs://ydb.serverless.yandexcloud.net:2135";
    std::string ydb_database = "/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub";
    std::string ydb_sa_key_file;
    std::string ydb_key_name;
    std::string ydb_sa_id;
    bool ydb_auth_configured = false;
    std::string web_access_mode = "lan";
    std::string aes_masked;
    std::string hmac_masked;
    bool aes_configured = false;
    bool hmac_configured = false;
    std::string env_path;
};

struct HitZone {
    Gdiplus::RectF rect;
    std::string action;
    int payload = 0;
};

struct AppState {
    HWND hwnd = nullptr;
    UINT dpi = 96;
    float dpi_scale = 1.0f;
    std::filesystem::path project_root;
    std::filesystem::path ini_path;
    AppConfig cfg;
    ThemePalette pal = get_theme_palette(ThemeMode::Dark);
    std::unique_ptr<PythonBridge> bridge;

    PageId page = PageId::Home;
    int selected_person_id = -1;
    int selected_journal_id = -1;
    int journal_filter = 0;  // 0=Все, 1=Зашли, 2=Ушли, 3=Неизвестные, 4=Аудит-лог
    int scroll_people = 0;
    int scroll_journal = 0;
    int scroll_accounts = 0;
    int scroll_cameras = 0;
    int scroll_camera_grid = 0;

    // Состояние Python ML-воркера и Control Plane v5.0
    bool worker_ready = false;
    bool cv2_ok = false;
    bool ml_ok = false;
    bool camera_running = false;
    bool installing_deps = false;
    bool web_running = false;
    std::string web_url = "http://127.0.0.1:5000";
    std::string web_mode = "lan";  // lan (Одна Wi-Fi сеть) | public (Для всех)
    std::string web_local_url = "http://127.0.0.1:5000";
    std::string web_network_url = "http://127.0.0.1:5000";
    int web_port = 5000;
    bool web_firewall_open = false;
    std::string db_backend = "sqlite";
    int pending_accounts = 0;
    double cpu_pct = 0.0;
    double ram_pct = 0.0;
    int ram_used_mb = 0;
    int ram_total_mb = 0;
    double disk_free_gb = 0.0;
    int backups_count = 0;

    std::string python_version;
    std::string python_exe;
    std::string ml_module = "none";
    int people_count = 0;
    int inside_count = 0;
    int today_visits = 0;
    int live_faces = 0;
    int live_latency_ms = 0;
    int live_confidence = 0;
    std::string live_matched_name;

    std::vector<PersonItem> people;
    std::vector<JournalItem> journal;
    std::vector<AccountItem> accounts;
    std::string roles_summary;
    std::vector<CameraItem> cameras;
    std::unordered_map<int, std::vector<uint8_t>> live_camera_frames;
    std::unordered_map<int, bool> running_camera_ids;
    std::vector<AuditItem> audit;
    VaultInfo vault;
    std::vector<std::string> logs;

    // Последний живой BMP-кадр с камеры в памяти (без блокировок диска)
    std::vector<uint8_t> live_bmp;

    // Кэш миниатюр фото людей и снимков из журнала (192×192 ARGB, без блокировок файлов)
    std::unordered_map<std::string, std::unique_ptr<Gdiplus::Bitmap>> thumb_cache;

    // Всплывающее уведомление (toast)
    std::string toast_text;
    std::string toast_kind = "info";
    bool toast_visible = false;

    // Интерактивные кликабельные зоны текущего кадра
    std::vector<HitZone> hits;
    std::string hovered_action;
    int hovered_payload = 0;
    bool tracking_mouse = false;
};

// --- Вспомогательные функции конвертации и цвета ---

std::wstring utf8_to_wide(const std::string& utf8) {
    if (utf8.empty()) return L"";
    const int size = MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, nullptr, 0);
    if (size <= 1) return L"";
    std::wstring out(static_cast<size_t>(size - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, utf8.c_str(), -1, out.data(), size);
    return out;
}

std::string wide_to_utf8(const std::wstring& wide) {
    if (wide.empty()) return "";
    const int size = WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1, nullptr, 0, nullptr, nullptr);
    if (size <= 1) return "";
    std::string out(static_cast<size_t>(size - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), -1, out.data(), size, nullptr, nullptr);
    return out;
}

Gdiplus::Color gp_color(RgbColor c, BYTE alpha = 255) {
    return Gdiplus::Color(alpha, c.r, c.g, c.b);
}

std::wstring get_initials_wide(const std::string& name_utf8) {
    std::wstring w = utf8_to_wide(name_utf8);
    std::wstring res;
    bool take = true;
    for (wchar_t ch : w) {
        if (ch == L' ' || ch == L'\t') {
            take = true;
        } else if (take) {
            res.push_back(ch);
            take = false;
            if (res.size() >= 2) break;
        }
    }
    return res.empty() ? L"?" : res;
}

Gdiplus::Color avatar_color_for(const std::string& name) {
    static const RgbColor kPalette[] = {
        {72, 126, 240},
        {99, 102, 241},
        {16, 185, 129},
        {14, 165, 233},
        {59, 130, 246},
        {100, 116, 139},
    };
    size_t h = 0;
    for (unsigned char c : name) h = h * 31 + c;
    return gp_color(kPalette[h % 6]);
}

std::string format_ru_date(const std::string& iso) {
    if (iso.size() >= 10 && iso[4] == '-' && iso[7] == '-') {
        return iso.substr(8, 2) + "." + iso.substr(5, 2) + "." + iso.substr(0, 4);
    }
    return iso;
}

Gdiplus::Bitmap* get_or_load_thumbnail(AppState* st, const std::string& photo_path) {
    if (!st || photo_path.empty()) return nullptr;
    auto it = st->thumb_cache.find(photo_path);
    if (it != st->thumb_cache.end()) {
        return it->second.get();
    }

    // Не переполняем память при сотнях записей
    if (st->thumb_cache.size() > 240) {
        st->thumb_cache.clear();
    }

    std::ifstream in(std::filesystem::path(utf8_to_wide(photo_path)), std::ios::binary);
    if (!in.is_open()) {
        st->thumb_cache.emplace(photo_path, nullptr);
        return nullptr;
    }
    std::vector<uint8_t> bytes((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    if (bytes.size() < 32) {
        st->thumb_cache.emplace(photo_path, nullptr);
        return nullptr;
    }

    HGLOBAL hMem = GlobalAlloc(GMEM_MOVEABLE, bytes.size());
    if (!hMem) return nullptr;
    if (void* ptr = GlobalLock(hMem)) {
        std::memcpy(ptr, bytes.data(), bytes.size());
        GlobalUnlock(hMem);
    } else {
        GlobalFree(hMem);
        return nullptr;
    }

    IStream* stream = nullptr;
    if (CreateStreamOnHGlobal(hMem, TRUE, &stream) != S_OK || !stream) {
        GlobalFree(hMem);
        return nullptr;
    }

    std::unique_ptr<Gdiplus::Bitmap> src(Gdiplus::Bitmap::FromStream(stream));
    stream->Release();

    if (!src || src->GetLastStatus() != Gdiplus::Ok || src->GetWidth() == 0 || src->GetHeight() == 0) {
        st->thumb_cache.emplace(photo_path, nullptr);
        return nullptr;
    }

    // Копируем в независимый чёткий квадратный 192x192 кроп (2x запас чёткости для 2K 150% и 4K 200%!)
    const int kThumbSize = 192;
    auto thumb = std::make_unique<Gdiplus::Bitmap>(kThumbSize, kThumbSize, PixelFormat32bppARGB);
    Gdiplus::Graphics tg(thumb.get());
    tg.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
    tg.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
    tg.SetSmoothingMode(Gdiplus::SmoothingModeHighQuality);
    tg.SetCompositingQuality(Gdiplus::CompositingQualityHighQuality);

    const UINT sw = src->GetWidth();
    const UINT sh = src->GetHeight();
    const UINT side = std::min(sw, sh);
    const INT sx = static_cast<INT>((sw - side) / 2);
    const INT sy = static_cast<INT>((sh - side) / 2);

    Gdiplus::ImageAttributes attrs;
    attrs.SetWrapMode(Gdiplus::WrapModeTileFlipXY);
    tg.DrawImage(
        src.get(),
        Gdiplus::Rect(0, 0, kThumbSize, kThumbSize),
        sx,
        sy,
        static_cast<INT>(side),
        static_cast<INT>(side),
        Gdiplus::UnitPixel,
        &attrs);

    Gdiplus::Bitmap* raw_ptr = thumb.get();
    st->thumb_cache.emplace(photo_path, std::move(thumb));
    return raw_ptr;
}

void push_log(AppState* st, const std::string& msg) {
    st->logs.push_back(msg);
    if (st->logs.size() > 60) {
        st->logs.erase(st->logs.begin());
    }
}

void show_toast(AppState* st, const std::string& text, const std::string& kind = "info") {
    st->toast_text = text;
    st->toast_kind = kind;
    st->toast_visible = true;
    if (st->hwnd) {
        KillTimer(st->hwnd, TIMER_TOAST_ID);
        SetTimer(st->hwnd, TIMER_TOAST_ID, 3800, nullptr);
        InvalidateRect(st->hwnd, nullptr, FALSE);
    }
}

void apply_window_dwm_style(HWND hwnd, bool dark) {
    const BOOL d = dark ? TRUE : FALSE;
    DwmSetWindowAttribute(hwnd, 20, &d, sizeof(d));  // DWMWA_USE_IMMERSIVE_DARK_MODE
    const DWORD corner_pref = 2;                     // DWMWCP_ROUND (Windows 11)
    DwmSetWindowAttribute(hwnd, 33, &corner_pref, sizeof(corner_pref));
}

// --- Примитивы сглаженной отрисовки GDI+ ---

void build_round_rect(Gdiplus::GraphicsPath& path, const Gdiplus::RectF& r, float radius) {
    const float d = std::min(radius * 2.0f, std::min(r.Width, r.Height));
    if (d <= 0.5f) {
        path.AddRectangle(r);
        return;
    }
    path.AddArc(r.X, r.Y, d, d, 180.0f, 90.0f);
    path.AddArc(r.X + r.Width - d, r.Y, d, d, 270.0f, 90.0f);
    path.AddArc(r.X + r.Width - d, r.Y + r.Height - d, d, d, 0.0f, 90.0f);
    path.AddArc(r.X, r.Y + r.Height - d, d, d, 90.0f, 90.0f);
    path.CloseFigure();
}

void fill_round_rect(Gdiplus::Graphics& g, const Gdiplus::RectF& r, float radius, Gdiplus::Color fill) {
    Gdiplus::GraphicsPath path;
    build_round_rect(path, r, radius);
    Gdiplus::SolidBrush br(fill);
    g.FillPath(&br, &path);
}

void stroke_round_rect(Gdiplus::Graphics& g, const Gdiplus::RectF& r, float radius, Gdiplus::Color stroke, float width = 1.0f) {
    Gdiplus::GraphicsPath path;
    build_round_rect(path, r, radius);
    Gdiplus::Pen pen(stroke, width);
    g.DrawPath(&pen, &path);
}

void draw_text(
    Gdiplus::Graphics& g,
    const std::wstring& text,
    const Gdiplus::RectF& rect,
    float size_px,
    Gdiplus::Color color,
    bool bold = false,
    Gdiplus::StringAlignment h_align = Gdiplus::StringAlignmentNear,
    Gdiplus::StringAlignment v_align = Gdiplus::StringAlignmentCenter,
    const wchar_t* family_name = L"Segoe UI") {
    Gdiplus::FontFamily ff(family_name);
    Gdiplus::Font font(&ff, size_px, bold ? Gdiplus::FontStyleBold : Gdiplus::FontStyleRegular, Gdiplus::UnitPixel);
    Gdiplus::SolidBrush br(color);
    Gdiplus::StringFormat fmt;
    fmt.SetAlignment(h_align);
    fmt.SetLineAlignment(v_align);
    fmt.SetTrimming(Gdiplus::StringTrimmingEllipsisCharacter);
    fmt.SetFormatFlags(Gdiplus::StringFormatFlagsNoWrap);
    g.DrawString(text.c_str(), -1, &font, rect, &fmt, &br);
}

void add_hit(AppState* st, const Gdiplus::RectF& r, const std::string& action, int payload = 0) {
    st->hits.push_back(HitZone{r, action, payload});
}

void draw_avatar_photo(
    Gdiplus::Graphics& g,
    AppState* st,
    const std::string& photo_path,
    const std::string& name,
    const Gdiplus::RectF& rect,
    float radius) {
    if (Gdiplus::Bitmap* bmp = get_or_load_thumbnail(st, photo_path)) {
        Gdiplus::GraphicsPath clip_path;
        build_round_rect(clip_path, rect, radius);
        const Gdiplus::GraphicsState saved = g.Save();
        g.SetClip(&clip_path, Gdiplus::CombineModeIntersect);
        g.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
        g.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
        Gdiplus::ImageAttributes attrs;
        attrs.SetWrapMode(Gdiplus::WrapModeTileFlipXY);
        const Gdiplus::PointF dest_pts[3] = {
            {rect.X, rect.Y},
            {rect.X + rect.Width, rect.Y},
            {rect.X, rect.Y + rect.Height},
        };
        g.DrawImage(
            bmp,
            dest_pts,
            3,
            0.0f,
            0.0f,
            static_cast<Gdiplus::REAL>(bmp->GetWidth()),
            static_cast<Gdiplus::REAL>(bmp->GetHeight()),
            Gdiplus::UnitPixel,
            &attrs);
        g.Restore(saved);
        stroke_round_rect(g, rect, radius, gp_color(st->pal.border), 1.0f);
        return;
    }

    fill_round_rect(g, rect, radius, avatar_color_for(name));
    draw_text(
        g,
        get_initials_wide(name),
        rect,
        rect.Width >= 42.0f ? 14.5f : 12.0f,
        Gdiplus::Color(255, 255, 255, 255),
        true,
        Gdiplus::StringAlignmentCenter);
}

bool is_hovered(const AppState* st, const std::string& action, int payload = 0) {
    return st->hovered_action == action && st->hovered_payload == payload;
}

void draw_button(
    Gdiplus::Graphics& g,
    AppState* st,
    const Gdiplus::RectF& r,
    const std::wstring& label,
    const std::string& action,
    int payload,
    bool primary = false,
    bool danger = false) {
    add_hit(st, r, action, payload);
    const bool hov = is_hovered(st, action, payload);

    Gdiplus::Color bg = gp_color(hov ? st->pal.card_hover : st->pal.card_bg);
    Gdiplus::Color fg = gp_color(st->pal.text_primary);
    Gdiplus::Color brd = gp_color(hov ? st->pal.border_active : st->pal.border);

    if (primary) {
        bg = gp_color(hov ? st->pal.accent_hover : st->pal.accent);
        fg = gp_color(st->pal.accent_text);
        brd = bg;
    } else if (danger) {
        bg = gp_color(st->pal.danger, hov ? 255 : 225);
        fg = Gdiplus::Color(255, 255, 255, 255);
        brd = bg;
    }

    fill_round_rect(g, r, 10.0f, bg);
    stroke_round_rect(g, r, 10.0f, brd, 1.0f);
    draw_text(g, label, r, 13.5f, fg, true, Gdiplus::StringAlignmentCenter, Gdiplus::StringAlignmentCenter);
}

// --- Векторные иконки (ноль квадратов вместо эмодзи!) ---

void draw_icon_shield(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::PointF pts[5] = {
        {cx, cy - 10.0f},
        {cx + 9.0f, cy - 6.0f},
        {cx + 8.0f, cy + 3.5f},
        {cx, cy + 10.5f},
        {cx - 8.0f, cy + 3.5f},
    };
    Gdiplus::PointF full[6] = {pts[0], pts[1], pts[2], pts[3], pts[4], {cx - 9.0f, cy - 6.0f}};
    Gdiplus::SolidBrush br(col);
    g.FillPolygon(&br, full, 6);
}

void draw_icon_users(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::SolidBrush br(col);
    g.FillEllipse(&br, cx - 4.0f, cy - 9.0f, 8.0f, 8.0f);
    Gdiplus::GraphicsPath body;
    body.AddArc(cx - 9.0f, cy + 1.0f, 18.0f, 14.0f, 180.0f, 180.0f);
    body.CloseFigure();
    g.FillPath(&br, &body);
}

void draw_icon_journal(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::Pen pen(col, 2.0f);
    pen.SetStartCap(Gdiplus::LineCapRound);
    pen.SetEndCap(Gdiplus::LineCapRound);
    g.DrawRectangle(&pen, cx - 8.0f, cy - 8.0f, 16.0f, 16.0f);
    g.DrawLine(&pen, cx - 4.5f, cy - 3.0f, cx + 4.5f, cy - 3.0f);
    g.DrawLine(&pen, cx - 4.5f, cy + 1.0f, cx + 4.5f, cy + 1.0f);
    g.DrawLine(&pen, cx - 4.5f, cy + 5.0f, cx + 2.0f, cy + 5.0f);
}

void draw_icon_gear(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::Pen pen(col, 2.2f);
    g.DrawEllipse(&pen, cx - 4.0f, cy - 4.0f, 8.0f, 8.0f);
    for (int i = 0; i < 8; ++i) {
        const float a = static_cast<float>(i) * 3.1415926f / 4.0f;
        g.DrawLine(&pen, cx + std::cos(a) * 5.8f, cy + std::sin(a) * 5.8f, cx + std::cos(a) * 9.5f, cy + std::sin(a) * 9.5f);
    }
}

void draw_icon_key(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::Pen pen(col, 2.1f);
    pen.SetStartCap(Gdiplus::LineCapRound);
    pen.SetEndCap(Gdiplus::LineCapRound);
    g.DrawEllipse(&pen, cx - 9.0f, cy - 4.5f, 9.0f, 9.0f);
    g.DrawLine(&pen, cx, cy, cx + 9.0f, cy);
    g.DrawLine(&pen, cx + 5.5f, cy, cx + 5.5f, cy + 4.0f);
    g.DrawLine(&pen, cx + 9.0f, cy, cx + 9.0f, cy + 4.0f);
}

void draw_icon_camera(Gdiplus::Graphics& g, float cx, float cy, Gdiplus::Color col) {
    Gdiplus::Pen pen(col, 2.0f);
    pen.SetStartCap(Gdiplus::LineCapRound);
    pen.SetEndCap(Gdiplus::LineCapRound);
    g.DrawRectangle(&pen, cx - 9.5f, cy - 5.5f, 13.0f, 11.0f);
    Gdiplus::PointF lens[3] = {
        {cx + 4.5f, cy},
        {cx + 9.5f, cy - 4.5f},
        {cx + 9.5f, cy + 4.5f},
    };
    g.DrawPolygon(&pen, lens, 3);
}

void draw_icon_theme(Gdiplus::Graphics& g, float cx, float cy, bool is_dark, Gdiplus::Color col, Gdiplus::Color bg_col) {
    Gdiplus::Pen pen(col, 1.9f);
    if (is_dark) {
        // Солнце (переключить на светлую)
        g.DrawEllipse(&pen, cx - 4.5f, cy - 4.5f, 9.0f, 9.0f);
        for (int i = 0; i < 8; ++i) {
            const float a = static_cast<float>(i) * 3.1415926f / 4.0f;
            g.DrawLine(&pen, cx + std::cos(a) * 6.5f, cy + std::sin(a) * 6.5f, cx + std::cos(a) * 9.5f, cy + std::sin(a) * 9.5f);
        }
    } else {
        // Луна (переключить на тёмную)
        Gdiplus::SolidBrush br(col);
        g.FillEllipse(&br, cx - 7.5f, cy - 7.5f, 15.0f, 15.0f);
        Gdiplus::SolidBrush cut(bg_col);
        g.FillEllipse(&cut, cx - 2.0f, cy - 9.0f, 13.0f, 13.0f);
    }
}

// --- Чёткая HiDPI-отрисовка живого BMP-кадра камеры через GDI+ HighQualityBicubic ---

bool draw_bmp_in_rect(Gdiplus::Graphics& g, const std::vector<uint8_t>& bmp, const Gdiplus::RectF& target, float radius) {
    if (bmp.size() < sizeof(BITMAPFILEHEADER) + sizeof(BITMAPINFOHEADER)) return false;
    const auto* fh = reinterpret_cast<const BITMAPFILEHEADER*>(bmp.data());
    if (fh->bfType != 0x4D42) return false;
    const auto* ih = reinterpret_cast<const BITMAPINFOHEADER*>(bmp.data() + sizeof(BITMAPFILEHEADER));
    if (fh->bfOffBits >= bmp.size() || ih->biWidth <= 0 || ih->biHeight == 0) return false;

    const int src_w = ih->biWidth;
    const int src_h = std::abs(ih->biHeight);
    if (src_w <= 0 || src_h <= 0) return false;

    const size_t stride = ((static_cast<size_t>(src_w) * 3 + 3) / 4) * 4;
    if (fh->bfOffBits + stride * static_cast<size_t>(src_h) > bmp.size()) return false;

    Gdiplus::Bitmap frame_bmp(
        reinterpret_cast<const BITMAPINFO*>(ih),
        const_cast<uint8_t*>(bmp.data() + fh->bfOffBits));
    if (frame_bmp.GetLastStatus() != Gdiplus::Ok) return false;

    // Сохраняем исходные пропорции (aspect-fit) — камера никогда не растягивается и не сплющивается!
    const float scale = std::min(target.Width / static_cast<float>(src_w), target.Height / static_cast<float>(src_h));
    const float rw = std::max(1.0f, static_cast<float>(src_w) * scale);
    const float rh = std::max(1.0f, static_cast<float>(src_h) * scale);
    const Gdiplus::RectF dst{
        target.X + (target.Width - rw) * 0.5f,
        target.Y + (target.Height - rh) * 0.5f,
        rw,
        rh,
    };

    Gdiplus::GraphicsPath clip_path;
    build_round_rect(clip_path, target, radius);
    const Gdiplus::GraphicsState saved = g.Save();
    g.SetClip(&clip_path, Gdiplus::CombineModeIntersect);
    g.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
    g.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
    Gdiplus::ImageAttributes attrs;
    attrs.SetWrapMode(Gdiplus::WrapModeTileFlipXY);
    const Gdiplus::PointF dest_pts[3] = {
        {dst.X, dst.Y},
        {dst.X + dst.Width, dst.Y},
        {dst.X, dst.Y + dst.Height},
    };
    g.DrawImage(
        &frame_bmp,
        dest_pts,
        3,
        0.0f,
        0.0f,
        static_cast<Gdiplus::REAL>(src_w),
        static_cast<Gdiplus::REAL>(src_h),
        Gdiplus::UnitPixel,
        &attrs);
    g.Restore(saved);
    return true;
}

// --- Фирменный HiDPI-диалог ввода в стиле Cerberus (Тёмная/Светлая тема + выбор key.json) ---

constexpr int ID_DLG_BROWSE = 205;
constexpr int ID_DLG_CLOSE = 206;

std::string pick_image_file(HWND owner) {
    wchar_t file_buf[MAX_PATH]{};
    OPENFILENAMEW ofn{};
    ofn.lStructSize = sizeof(ofn);
    ofn.hwndOwner = owner;
    ofn.lpstrFilter = L"Изображения (*.jpg;*.jpeg;*.png;*.bmp)\0*.jpg;*.jpeg;*.png;*.bmp\0Все файлы (*.*)\0*.*\0";
    ofn.lpstrFile = file_buf;
    ofn.nMaxFile = MAX_PATH;
    ofn.Flags = OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST;
    if (GetOpenFileNameW(&ofn)) {
        return wide_to_utf8(file_buf);
    }
    return "";
}

std::string pick_json_file(HWND owner) {
    wchar_t file_buf[MAX_PATH]{};
    OPENFILENAMEW ofn{};
    ofn.lStructSize = sizeof(ofn);
    ofn.hwndOwner = owner;
    ofn.lpstrTitle = L"Выберите JSON-ключ сервисного аккаунта Yandex Cloud (key.json)";
    ofn.lpstrFilter = L"Ключ сервисного аккаунта (*.json)\0*.json\0Все файлы (*.*)\0*.*\0";
    ofn.lpstrFile = file_buf;
    ofn.nMaxFile = MAX_PATH;
    ofn.Flags = OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST;
    if (GetOpenFileNameW(&ofn)) {
        return wide_to_utf8(file_buf);
    }
    return "";
}

struct FormDialogData {
    std::wstring title;
    std::wstring subtitle;
    std::wstring label1 = L"Имя и фамилия:";
    std::wstring label2 = L"Группа / Класс / Отдел:";
    std::wstring label3;
    std::wstring ok_text = L"Сохранить";
    std::wstring browse_text = L"Выбрать JSON...";
    std::wstring val1;
    std::wstring val2 = L"10 класс";
    std::wstring val3;
    bool field3_file_picker = false;
    float dpi_scale = 1.0f;
    ThemePalette pal = get_theme_palette(ThemeMode::Dark);
    bool accepted = false;
    HWND edit1 = nullptr;
    HWND edit2 = nullptr;
    HWND edit3 = nullptr;
    HWND btn_browse = nullptr;
    HWND btn_ok = nullptr;
    HWND btn_cancel = nullptr;
    HWND btn_close = nullptr;
    HFONT font_edit = nullptr;
    HFONT font_label = nullptr;
    HFONT font_btn = nullptr;
    HBRUSH bg_brush = nullptr;
    HBRUSH edit_brush = nullptr;
    RECT field1_box{};
    RECT field2_box{};
    RECT field3_box{};
};

void draw_dlg_owner_button(const DRAWITEMSTRUCT* dis, const FormDialogData* data) {
    if (!dis || !data) return;
    const int id = static_cast<int>(dis->CtlID);
    const bool pressed = (dis->itemState & ODS_SELECTED) != 0;
    const bool focused = (dis->itemState & ODS_FOCUS) != 0;
    const float s = data->dpi_scale;

    Gdiplus::Graphics g(dis->hDC);
    g.SetSmoothingMode(Gdiplus::SmoothingModeHighQuality);
    g.SetTextRenderingHint(Gdiplus::TextRenderingHintClearTypeGridFit);

    const Gdiplus::RectF full(
        static_cast<Gdiplus::REAL>(dis->rcItem.left),
        static_cast<Gdiplus::REAL>(dis->rcItem.top),
        static_cast<Gdiplus::REAL>(dis->rcItem.right - dis->rcItem.left),
        static_cast<Gdiplus::REAL>(dis->rcItem.bottom - dis->rcItem.top));

    Gdiplus::SolidBrush parent_bg(gp_color(id == ID_DLG_CLOSE ? data->pal.titlebar_bg : data->pal.card_bg));
    g.FillRectangle(&parent_bg, full);

    const Gdiplus::RectF r(full.X + 1.0f, full.Y + 1.0f, full.Width - 2.0f, full.Height - 2.0f);
    const float rad = std::max(6.0f, 9.0f * s);

    RgbColor fill = data->pal.window_bg;
    RgbColor stroke = focused ? data->pal.border_active : data->pal.border;
    RgbColor text_col = data->pal.text_primary;
    bool bold = false;

    if (id == IDOK) {
        fill = pressed ? data->pal.accent_hover : data->pal.accent;
        stroke = fill;
        text_col = data->pal.accent_text;
        bold = true;
    } else if (id == ID_DLG_BROWSE) {
        fill = pressed ? data->pal.card_hover : data->pal.card_selected;
        stroke = data->pal.border_active;
        text_col = data->pal.tag_blue;
        bold = true;
    } else if (id == ID_DLG_CLOSE) {
        fill = pressed ? data->pal.danger : data->pal.titlebar_bg;
        stroke = pressed ? data->pal.danger : data->pal.border;
        text_col = pressed ? data->pal.accent_text : data->pal.text_muted;
        bold = true;
    } else if (pressed) {
        fill = data->pal.card_hover;
    }

    fill_round_rect(g, r, rad, gp_color(fill));
    stroke_round_rect(g, r, rad, gp_color(stroke), std::max(1.0f, s));

    wchar_t txt[128]{};
    GetWindowTextW(dis->hwndItem, txt, 127);

    Gdiplus::FontFamily ff(L"Segoe UI");
    Gdiplus::Font f(&ff, 12.5f * s, bold ? Gdiplus::FontStyleBold : Gdiplus::FontStyleRegular, Gdiplus::UnitPixel);
    Gdiplus::SolidBrush tb(gp_color(text_col));
    Gdiplus::StringFormat fmt;
    fmt.SetAlignment(Gdiplus::StringAlignmentCenter);
    fmt.SetLineAlignment(Gdiplus::StringAlignmentCenter);
    g.DrawString(txt, -1, &f, r, &fmt, &tb);
}

LRESULT CALLBACK form_dialog_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    auto* data = reinterpret_cast<FormDialogData*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    switch (msg) {
        case WM_CREATE: {
            auto* cs = reinterpret_cast<CREATESTRUCTW*>(lParam);
            data = static_cast<FormDialogData*>(cs->lpCreateParams);
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(data));
            apply_window_dwm_style(hwnd, data->pal.use_dark_titlebar);

            const float s = data->dpi_scale;
            auto sc = [s](float v) { return scale_dip_px(v, s); };
            const bool has3 = !data->label3.empty();
            const int inner_w = sc(496.0f);
            const int pad_x = sc(22.0f);

            data->bg_brush = CreateSolidBrush(RGB(data->pal.card_bg.r, data->pal.card_bg.g, data->pal.card_bg.b));
            data->edit_brush = CreateSolidBrush(RGB(data->pal.window_bg.r, data->pal.window_bg.g, data->pal.window_bg.b));
            data->font_label = CreateFontW(-sc(12.5f), 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
            data->font_edit = CreateFontW(-sc(14.0f), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
            data->font_btn = CreateFontW(-sc(13.0f), 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");

            data->btn_close = CreateWindowW(
                L"BUTTON", L"×", WS_CHILD | WS_VISIBLE | BS_OWNERDRAW,
                sc(492.0f), sc(14.0f), sc(30.0f), sc(28.0f), hwnd, reinterpret_cast<HMENU>(static_cast<intptr_t>(ID_DLG_CLOSE)), cs->hInstance, nullptr);

            const int y1 = sc(76.0f);
            HWND l1 = CreateWindowW(L"STATIC", data->label1.c_str(), WS_CHILD | WS_VISIBLE, pad_x, y1, inner_w, sc(18.0f), hwnd, nullptr, cs->hInstance, nullptr);
            data->field1_box = {pad_x, y1 + sc(22.0f), pad_x + inner_w, y1 + sc(56.0f)};
            data->edit1 = CreateWindowW(
                L"EDIT", data->val1.c_str(), WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL,
                data->field1_box.left + sc(10.0f), data->field1_box.top + sc(7.0f),
                (data->field1_box.right - data->field1_box.left) - sc(20.0f), sc(20.0f),
                hwnd, reinterpret_cast<HMENU>(201), cs->hInstance, nullptr);

            const int y2 = sc(144.0f);
            HWND l2 = CreateWindowW(L"STATIC", data->label2.c_str(), WS_CHILD | WS_VISIBLE, pad_x, y2, inner_w, sc(18.0f), hwnd, nullptr, cs->hInstance, nullptr);
            data->field2_box = {pad_x, y2 + sc(22.0f), pad_x + inner_w, y2 + sc(56.0f)};
            data->edit2 = CreateWindowW(
                L"EDIT", data->val2.c_str(), WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL,
                data->field2_box.left + sc(10.0f), data->field2_box.top + sc(7.0f),
                (data->field2_box.right - data->field2_box.left) - sc(20.0f), sc(20.0f),
                hwnd, reinterpret_cast<HMENU>(202), cs->hInstance, nullptr);

            HWND l3 = nullptr;
            if (has3) {
                const int y3 = sc(212.0f);
                l3 = CreateWindowW(L"STATIC", data->label3.c_str(), WS_CHILD | WS_VISIBLE, pad_x, y3, inner_w, sc(18.0f), hwnd, nullptr, cs->hInstance, nullptr);
                const int browse_w = data->field3_file_picker ? sc(142.0f) : 0;
                const int browse_gap = data->field3_file_picker ? sc(10.0f) : 0;
                const int edit3_box_w = inner_w - browse_w - browse_gap;
                data->field3_box = {pad_x, y3 + sc(22.0f), pad_x + edit3_box_w, y3 + sc(56.0f)};
                data->edit3 = CreateWindowW(
                    L"EDIT", data->val3.c_str(), WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL,
                    data->field3_box.left + sc(10.0f), data->field3_box.top + sc(7.0f),
                    (data->field3_box.right - data->field3_box.left) - sc(20.0f), sc(20.0f),
                    hwnd, reinterpret_cast<HMENU>(203), cs->hInstance, nullptr);
                if (data->field3_file_picker) {
                    data->btn_browse = CreateWindowW(
                        L"BUTTON", data->browse_text.c_str(), WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
                        data->field3_box.right + browse_gap, data->field3_box.top, browse_w, sc(34.0f),
                        hwnd, reinterpret_cast<HMENU>(static_cast<intptr_t>(ID_DLG_BROWSE)), cs->hInstance, nullptr);
                }
            }

            const int btn_y = has3 ? sc(292.0f) : sc(220.0f);
            data->btn_ok = CreateWindowW(
                L"BUTTON", data->ok_text.c_str(), WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
                pad_x + inner_w - sc(232.0f), btn_y, sc(130.0f), sc(36.0f),
                hwnd, reinterpret_cast<HMENU>(IDOK), cs->hInstance, nullptr);
            data->btn_cancel = CreateWindowW(
                L"BUTTON", L"Отмена", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
                pad_x + inner_w - sc(94.0f), btn_y, sc(94.0f), sc(36.0f),
                hwnd, reinterpret_cast<HMENU>(IDCANCEL), cs->hInstance, nullptr);

            for (HWND h : {l1, l2, l3}) {
                if (h) SendMessageW(h, WM_SETFONT, reinterpret_cast<WPARAM>(data->font_label), TRUE);
            }
            for (HWND h : {data->edit1, data->edit2, data->edit3}) {
                if (h) SendMessageW(h, WM_SETFONT, reinterpret_cast<WPARAM>(data->font_edit), TRUE);
            }
            for (HWND h : {data->btn_browse, data->btn_ok, data->btn_cancel, data->btn_close}) {
                if (h) SendMessageW(h, WM_SETFONT, reinterpret_cast<WPARAM>(data->font_btn), TRUE);
            }
            SetFocus(data->field3_file_picker && data->edit3 ? data->edit3 : data->edit1);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
        case WM_PAINT: {
            PAINTSTRUCT ps{};
            HDC hdc = BeginPaint(hwnd, &ps);
            if (data) {
                RECT rc{};
                GetClientRect(hwnd, &rc);
                const float s = data->dpi_scale;
                const float fw = static_cast<float>(rc.right - rc.left);
                const float fh = static_cast<float>(rc.bottom - rc.top);

                Gdiplus::Graphics g(hdc);
                g.SetSmoothingMode(Gdiplus::SmoothingModeHighQuality);
                g.SetTextRenderingHint(Gdiplus::TextRenderingHintClearTypeGridFit);

                // Фон карточки в фирменном стиле Cerberus
                Gdiplus::SolidBrush bg(gp_color(data->pal.card_bg));
                g.FillRectangle(&bg, 0.0f, 0.0f, fw, fh);

                // Верхняя шапка диалога
                Gdiplus::SolidBrush hdr_bg(gp_color(data->pal.titlebar_bg));
                g.FillRectangle(&hdr_bg, 0.0f, 0.0f, fw, 60.0f * s);
                Gdiplus::Pen sep(gp_color(data->pal.border), std::max(1.0f, s));
                g.DrawLine(&sep, 0.0f, 60.0f * s, fw, 60.0f * s);

                // Значок бренда FA в шапке
                const Gdiplus::RectF badge(20.0f * s, 14.0f * s, 32.0f * s, 32.0f * s);
                fill_round_rect(g, badge, 8.0f * s, gp_color(data->pal.brand_badge));
                {
                    Gdiplus::FontFamily ff(L"Segoe UI");
                    Gdiplus::Font bf(&ff, 13.5f * s, Gdiplus::FontStyleBold, Gdiplus::UnitPixel);
                    Gdiplus::SolidBrush bt(gp_color(data->pal.brand_text));
                    Gdiplus::StringFormat fmt;
                    fmt.SetAlignment(Gdiplus::StringAlignmentCenter);
                    fmt.SetLineAlignment(Gdiplus::StringAlignmentCenter);
                    g.DrawString(L"FA", -1, &bf, badge, &fmt, &bt);

                    Gdiplus::Font tf(&ff, 15.0f * s, Gdiplus::FontStyleBold, Gdiplus::UnitPixel);
                    Gdiplus::SolidBrush tt(gp_color(data->pal.text_primary));
                    Gdiplus::StringFormat lfmt;
                    lfmt.SetAlignment(Gdiplus::StringAlignmentNear);
                    lfmt.SetLineAlignment(Gdiplus::StringAlignmentCenter);
                    const bool has_sub = !data->subtitle.empty();
                    g.DrawString(
                        data->title.c_str(), -1, &tf,
                        Gdiplus::RectF(62.0f * s, (has_sub ? 10.0f : 18.0f) * s, fw - 120.0f * s, 22.0f * s),
                        &lfmt, &tt);
                    if (has_sub) {
                        Gdiplus::Font sf(&ff, 11.5f * s, Gdiplus::FontStyleRegular, Gdiplus::UnitPixel);
                        Gdiplus::SolidBrush st_br(gp_color(data->pal.tag_blue));
                        g.DrawString(
                            data->subtitle.c_str(), -1, &sf,
                            Gdiplus::RectF(62.0f * s, 33.0f * s, fw - 120.0f * s, 18.0f * s),
                            &lfmt, &st_br);
                    }
                }

                // Скруглённые рамки вокруг полей ввода
                auto paint_box = [&](const RECT& b) {
                    if (b.right <= b.left) return;
                    Gdiplus::RectF rf(
                        static_cast<Gdiplus::REAL>(b.left),
                        static_cast<Gdiplus::REAL>(b.top),
                        static_cast<Gdiplus::REAL>(b.right - b.left),
                        static_cast<Gdiplus::REAL>(b.bottom - b.top));
                    fill_round_rect(g, rf, 9.0f * s, gp_color(data->pal.window_bg));
                    stroke_round_rect(g, rf, 9.0f * s, gp_color(data->pal.border), std::max(1.0f, s));
                };
                paint_box(data->field1_box);
                paint_box(data->field2_box);
                if (!data->label3.empty()) paint_box(data->field3_box);

                // Внешняя тонкая рамка окна
                Gdiplus::Pen outer(gp_color(data->pal.border_active, 150), std::max(1.0f, s));
                g.DrawRectangle(&outer, 0.5f, 0.5f, fw - 1.5f, fh - 1.5f);
            }
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_NCHITTEST: {
            if (data) {
                POINT pt{GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)};
                ScreenToClient(hwnd, &pt);
                if (pt.y >= 0 && pt.y <= scale_dip_px(60.0f, data->dpi_scale) && pt.x < scale_dip_px(482.0f, data->dpi_scale)) {
                    return HTCAPTION;
                }
            }
            return HTCLIENT;
        }
        case WM_CTLCOLORSTATIC: {
            if (data) {
                HDC hdc = reinterpret_cast<HDC>(wParam);
                SetTextColor(hdc, RGB(data->pal.text_muted.r, data->pal.text_muted.g, data->pal.text_muted.b));
                SetBkColor(hdc, RGB(data->pal.card_bg.r, data->pal.card_bg.g, data->pal.card_bg.b));
                return reinterpret_cast<LRESULT>(data->bg_brush);
            }
            break;
        }
        case WM_CTLCOLOREDIT: {
            if (data) {
                HDC hdc = reinterpret_cast<HDC>(wParam);
                SetTextColor(hdc, RGB(data->pal.text_primary.r, data->pal.text_primary.g, data->pal.text_primary.b));
                SetBkColor(hdc, RGB(data->pal.window_bg.r, data->pal.window_bg.g, data->pal.window_bg.b));
                return reinterpret_cast<LRESULT>(data->edit_brush);
            }
            break;
        }
        case WM_DRAWITEM: {
            draw_dlg_owner_button(reinterpret_cast<const DRAWITEMSTRUCT*>(lParam), data);
            return TRUE;
        }
        case WM_COMMAND: {
            const int id = LOWORD(wParam);
            if (id == ID_DLG_BROWSE && data && data->edit3) {
                const std::string chosen = pick_json_file(hwnd);
                if (!chosen.empty()) {
                    SetWindowTextW(data->edit3, utf8_to_wide(chosen).c_str());
                }
                return 0;
            }
            if (id == IDOK && data) {
                wchar_t buf1[512]{};
                wchar_t buf2[512]{};
                wchar_t buf3[512]{};
                GetWindowTextW(data->edit1, buf1, 511);
                GetWindowTextW(data->edit2, buf2, 511);
                if (data->edit3) GetWindowTextW(data->edit3, buf3, 511);
                data->val1 = buf1;
                data->val2 = buf2;
                data->val3 = buf3;
                data->accepted = !data->val1.empty();
                DestroyWindow(hwnd);
                return 0;
            }
            if ((id == IDCANCEL || id == ID_DLG_CLOSE) && data) {
                data->accepted = false;
                DestroyWindow(hwnd);
                return 0;
            }
            break;
        }
        case WM_CLOSE:
            DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            if (data) {
                if (data->font_edit) DeleteObject(data->font_edit);
                if (data->font_label) DeleteObject(data->font_label);
                if (data->font_btn) DeleteObject(data->font_btn);
                if (data->bg_brush) DeleteObject(data->bg_brush);
                if (data->edit_brush) DeleteObject(data->edit_brush);
            }
            return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

bool prompt_form_dialog(HWND parent, FormDialogData& data) {
    static bool registered = false;
    HINSTANCE hInst = GetModuleHandleW(nullptr);
    if (!registered) {
        WNDCLASSEXW wc{};
        wc.cbSize = sizeof(wc);
        wc.lpfnWndProc = form_dialog_proc;
        wc.hInstance = hInst;
        wc.hbrBackground = nullptr;
        wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
        wc.lpszClassName = L"CerberusFormDialogV5";
        RegisterClassExW(&wc);
        registered = true;
    }

    RECT pr{};
    GetWindowRect(parent, &pr);
    const bool has3 = !data.label3.empty();
    const int dlg_w = scale_dip_px(540.0f, data.dpi_scale);
    const int dlg_h = scale_dip_px(has3 ? 350.0f : 278.0f, data.dpi_scale);
    const int x = pr.left + (pr.right - pr.left - dlg_w) / 2;
    const int y = pr.top + (pr.bottom - pr.top - dlg_h) / 2;

    EnableWindow(parent, FALSE);
    HWND dlg = CreateWindowExW(
        WS_EX_TOOLWINDOW,
        L"CerberusFormDialogV5",
        data.title.c_str(),
        WS_POPUP | WS_VISIBLE | WS_CLIPCHILDREN,
        x,
        y,
        dlg_w,
        dlg_h,
        parent,
        nullptr,
        hInst,
        &data);

    MSG msg{};
    while (IsWindow(dlg) && GetMessageW(&msg, nullptr, 0, 0) > 0) {
        if (msg.message == WM_KEYDOWN && msg.wParam == VK_ESCAPE) {
            DestroyWindow(dlg);
            continue;
        }
        if (msg.message == WM_KEYDOWN && msg.wParam == VK_RETURN) {
            SendMessageW(dlg, WM_COMMAND, IDOK, 0);
            continue;
        }
        if (!IsDialogMessageW(dlg, &msg)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }

    EnableWindow(parent, TRUE);
    SetForegroundWindow(parent);
    return data.accepted;
}

bool prompt_person_details(HWND parent, const ThemePalette& pal, float dpi_scale, const std::wstring& title, std::string& out_name, std::string& out_group) {
    FormDialogData d;
    d.title = title;
    d.subtitle = L"Карточка сотрудника в локальной базе Cerberus";
    d.label1 = L"Имя и фамилия:";
    d.label2 = L"Группа / Класс / Отдел:";
    d.val2 = L"10 класс";
    d.ok_text = L"Добавить";
    d.dpi_scale = dpi_scale;
    d.pal = pal;
    if (prompt_form_dialog(parent, d)) {
        out_name = wide_to_utf8(d.val1);
        out_group = wide_to_utf8(d.val2);
        if (out_group.empty()) out_group = "10 класс";
        return true;
    }
    return false;
}

// --- Отрисовка всех 6 страниц Control Plane v5.0 ---

void render_page_home(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"КОНСОЛЬ АДМИНИСТРАТОРА (CONTROL PLANE)  ·  FACEID КАМЕРА", {x, y, w, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    const Gdiplus::RectF shell{x, y + 28, w, h - 28};
    fill_round_rect(g, shell, 16.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, shell, 16.0f, gp_color(st->pal.border), 1.0f);

    // Шапка карточки + 1-кнопочный рубильник Веб-сервера (Data Plane)
    draw_text(g, L"Cerberus Control Plane", {shell.X + 22, shell.Y + 14, 280, 24}, 17.0f, gp_color(st->pal.text_primary), true);
    const std::wstring mode_lbl = (st->web_mode == "public") ? L"Для всех (сеть)" : L"Одна Wi-Fi сеть";
    const std::wstring sub = st->camera_running
                                 ? (L"Камера активна · " + std::to_wstring(st->live_latency_ms) + L" мс · Сайт (" + mode_lbl + L"): " + (st->web_running ? utf8_to_wide(st->web_url) : L"выкл"))
                                 : (L"Веб-портал (" + mode_lbl + L"): " + std::wstring(st->web_running ? L"ВКЛЮЧЁН (" + utf8_to_wide(st->web_url) + L")" : L"ВЫКЛЮЧЕН"));
    draw_text(g, sub, {shell.X + 22, shell.Y + 38, shell.Width - 360, 18}, 12.0f, gp_color(st->web_running ? st->pal.tag_green : st->pal.text_muted), false);

    draw_button(
        g,
        st,
        {shell.X + shell.Width - 322, shell.Y + 16, 192, 32},
        st->web_running ? L"Веб-сайт: ВКЛ (Стоп)" : L"Веб-сайт: ВЫКЛ (Пуск)",
        "web_toggle",
        0,
        !st->web_running,
        st->web_running);
    draw_button(g, st, {shell.X + shell.Width - 120, shell.Y + 16, 98, 32}, L"Обновить", "refresh_all", 0);

    // Полоса статуса + live CPU/RAM/БД (клик по БД ведёт в Настройки и БД)
    const float bar_y = shell.Y + 68;
    const std::wstring kpi_left =
        L"В базе: " + std::to_wstring(st->people_count) +
        L"  |  Внутри: " + std::to_wstring(st->inside_count) +
        L"  |  Заявок RBAC: " + std::to_wstring(st->pending_accounts) +
        L"  |  CPU: " + std::to_wstring(static_cast<int>(std::round(st->cpu_pct))) + L"%" +
        L"  |  RAM: " + std::to_wstring(static_cast<int>(std::round(st->ram_pct))) + L"%";
    draw_text(g, kpi_left, {shell.X + 22, bar_y, shell.Width - 260, 18}, 12.0f, gp_color(st->pal.text_muted), false);

    const std::wstring db_tag =
        (st->db_backend == "yandex_ydb")
            ? L"БД: Yandex YDB (sql-base-face-id)"
            : (st->db_backend == "postgresql" ? L"БД: PostgreSQL" : L"БД: Локальная SQLite");
    const Gdiplus::RectF db_hit{shell.X + shell.Width - 250, bar_y - 2, 230, 22};
    add_hit(st, db_hit, "nav_page", 5);
    draw_text(g, db_tag, db_hit, 11.5f, gp_color(st->db_backend == "yandex_ydb" ? st->pal.tag_green : st->pal.tag_blue), true, Gdiplus::StringAlignmentFar);

    const float inner_y = shell.Y + 96;
    const float inner_h = shell.Height - 170;
    const float left_w = std::max(360.0f, shell.Width * 0.58f);
    const float right_x = shell.X + 22 + left_w + 18;
    const float right_w = std::max(220.0f, shell.Width - left_w - 62);

    // Левая область: видеопоток камеры
    const Gdiplus::RectF cam_rect{shell.X + 22, inner_y, left_w, std::max(220.0f, inner_h)};
    fill_round_rect(g, cam_rect, 14.0f, gp_color(st->pal.log_bg));
    stroke_round_rect(g, cam_rect, 14.0f, gp_color(st->camera_running ? st->pal.border_active : st->pal.border), st->camera_running ? 1.5f : 1.0f);

    if (!st->cameras.empty()) {
        const size_t count = st->cameras.size();
        const float gap = 7.0f;
        const int available_cols = std::max(1, static_cast<int>((cam_rect.Width - gap) / 180.0f));
        const int cols = std::min(static_cast<int>(count), available_cols);
        const int rows = static_cast<int>((count + static_cast<size_t>(cols) - 1) / static_cast<size_t>(cols));
        const float tile_w = (cam_rect.Width - gap * static_cast<float>(cols + 1)) / static_cast<float>(cols);
        const float tile_h = std::max(76.0f, std::min(112.0f, tile_w * 9.0f / 16.0f));
        const float content_h = gap + static_cast<float>(rows) * (tile_h + gap);
        const int max_scroll = std::max(0, static_cast<int>(std::ceil(content_h - cam_rect.Height)));
        st->scroll_camera_grid = std::clamp(st->scroll_camera_grid, 0, max_scroll);
        g.SetClip(cam_rect);
        for (size_t i = 0; i < count; ++i) {
            const int col = static_cast<int>(i % static_cast<size_t>(cols));
            const int row = static_cast<int>(i / static_cast<size_t>(cols));
            const Gdiplus::RectF tile{
                cam_rect.X + gap + static_cast<float>(col) * (tile_w + gap),
                cam_rect.Y + gap + static_cast<float>(row) * (tile_h + gap) - static_cast<float>(st->scroll_camera_grid),
                tile_w, tile_h
            };
            if (tile.Y + tile.Height < cam_rect.Y || tile.Y > cam_rect.Y + cam_rect.Height) continue;
            const auto& cam = st->cameras[i];
            fill_round_rect(g, tile, 9.0f, gp_color(st->pal.window_bg));
            stroke_round_rect(g, tile, 9.0f, gp_color(cam.running ? st->pal.border_active : st->pal.border), cam.running ? 1.4f : 1.0f);
            auto frame_it = st->live_camera_frames.find(cam.id);
            if (frame_it != st->live_camera_frames.end() && !frame_it->second.empty()) {
                draw_bmp_in_rect(g, frame_it->second, tile, 9.0f);
            } else {
                const std::wstring state = cam.connecting ? L"ПОДКЛЮЧЕНИЕ" : (cam.running ? L"ОЖИДАНИЕ КАДРА" : L"ОТКЛЮЧЕНА");
                draw_text(g, state, {tile.X + 5, tile.Y + tile.Height * 0.42f, tile.Width - 10, 20},
                          10.0f, gp_color(st->pal.text_muted), true, Gdiplus::StringAlignmentCenter);
            }
            const float label_h = std::min(20.0f, std::max(14.0f, tile.Height * 0.18f));
            Gdiplus::SolidBrush label_bg(Gdiplus::Color(165, 8, 14, 24));
            g.FillRectangle(&label_bg, tile.X, tile.Y + tile.Height - label_h, tile.Width, label_h);
            draw_text(g, utf8_to_wide(cam.name), {tile.X + 5, tile.Y + tile.Height - label_h, tile.Width - 10, label_h},
                      9.5f, Gdiplus::Color(255, 238, 244, 255), true, Gdiplus::StringAlignmentNear);
        }
        g.ResetClip();
    } else if (st->camera_running && !st->live_bmp.empty()) {
        draw_bmp_in_rect(g, st->live_bmp, cam_rect, 14.0f);
        stroke_round_rect(g, cam_rect, 14.0f, gp_color(st->pal.border_active), 1.5f);
    } else {
        const float cx = cam_rect.X + cam_rect.Width * 0.5f;
        const float cy = cam_rect.Y + cam_rect.Height * 0.44f;
        Gdiplus::Pen reticle(gp_color(st->pal.accent, 180), 2.2f);
        const float s = 34.0f, arm = 12.0f;
        g.DrawLine(&reticle, cx - s, cy - s, cx - s + arm, cy - s);
        g.DrawLine(&reticle, cx - s, cy - s, cx - s, cy - s + arm);
        g.DrawLine(&reticle, cx + s, cy - s, cx + s - arm, cy - s);
        g.DrawLine(&reticle, cx + s, cy - s, cx + s, cy - s + arm);
        g.DrawLine(&reticle, cx - s, cy + s, cx - s + arm, cy + s);
        g.DrawLine(&reticle, cx - s, cy + s, cx - s, cy + s - arm);
        g.DrawLine(&reticle, cx + s, cy + s, cx + s - arm, cy + s);
        g.DrawLine(&reticle, cx + s, cy + s, cx + s, cy + s - arm);
        g.DrawEllipse(&reticle, cx - 14.0f, cy - 18.0f, 28.0f, 34.0f);
        const std::wstring hint = st->cv2_ok
            ? L"Добавьте камеры в разделе «Камеры и зоны», затем нажмите «Запустить все»"
            : L"Установите OpenCV в разделе «Система» для запуска камер";
        draw_text(g, hint, {cam_rect.X + 20, cy + 48, cam_rect.Width - 40, 24}, 13.0f,
                  gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
    }

    // Правая область: мини-лента последних событий в стиле строк INCY
    draw_text(g, L"ПОСЛЕДНИЕ ПРОХОДЫ", {right_x, inner_y, right_w, 20}, 11.0f, gp_color(st->pal.text_muted), true);
    float ry = inner_y + 26;
    if (st->journal.empty()) {
        const Gdiplus::RectF empty_r{right_x, ry, right_w, 84};
        fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
        stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
        draw_text(g, L"Пока нет событий.\nЗапустите камеру или добавьте людей.", empty_r, 12.5f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
    } else {
        const size_t max_rows = std::min<size_t>(st->journal.size(), 5);
        for (size_t i = 0; i < max_rows; ++i) {
            if (ry + 60 > cam_rect.Y + cam_rect.Height) break;
            const auto& item = st->journal[i];
            const Gdiplus::RectF row{right_x, ry, right_w, 58};
            fill_round_rect(g, row, 11.0f, gp_color(i == 0 ? st->pal.card_selected : st->pal.window_bg));
            stroke_round_rect(g, row, 11.0f, gp_color(i == 0 ? st->pal.border_active : st->pal.border), i == 0 ? 1.3f : 1.0f);

            draw_avatar_photo(g, st, item.photo_path, item.name, {row.X + 10, row.Y + 10, 38, 38}, 9.0f);

            const bool is_unknown = (item.status == "Неизвестный");
            const bool is_exit = (item.status == "Ушёл");
            draw_text(g, utf8_to_wide(item.name), {row.X + 56, row.Y + 9, row.Width - 118, 20}, 13.0f, gp_color(st->pal.text_primary), true);
            const std::string sub_prefix = is_unknown
                                               ? ("Неизвестный · " + item.time)
                                               : (is_exit ? ("Ушёл в " + item.time) : ("Зашёл в " + item.time));
            const std::string sub_line = sub_prefix + "  ·  " + item.group;
            const RgbColor sub_col = is_unknown ? st->pal.danger : (is_exit ? st->pal.tag_amber : st->pal.tag_green);
            draw_text(g, utf8_to_wide(sub_line), {row.X + 56, row.Y + 31, row.Width - 118, 17}, 11.0f, gp_color(sub_col), false);

            const RgbColor dot_col = is_unknown ? st->pal.danger : (is_exit ? st->pal.warning : st->pal.success);
            Gdiplus::SolidBrush dot_br(gp_color(dot_col));
            g.FillEllipse(&dot_br, row.X + row.Width - 58, row.Y + 25, 7.0f, 7.0f);
            draw_text(g, !is_unknown ? (std::to_wstring(item.confidence_pct) + L"%") : L"n/a", {row.X + row.Width - 48, row.Y + 18, 42, 20}, 11.5f, gp_color(st->pal.text_muted), false);
            ry += 65;
        }
    }

    // Нижняя панель кнопок управления
    const float btn_y = shell.Y + shell.Height - 54;
    if (st->camera_running) {
        draw_button(g, st, {shell.X + 22, btn_y, 178, 38}, L"Остановить все", "stop_camera", 0, false, true);
    } else {
        draw_button(g, st, {shell.X + 22, btn_y, 178, 38}, L"Запустить все камеры", "start_camera", 0, true, false);
    }
    draw_button(g, st, {shell.X + 212, btn_y, 162, 38}, L"Распознать кадр", "snap_recognize", 0);
    draw_button(g, st, {shell.X + 386, btn_y, 186, 38}, L"+ Сфотать в базу", "add_person_camera", 0);
}

void render_page_people(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"БАЗА ЛЮДЕЙ  ·  ЭТАЛОНЫ FACEID", {x, y, 360, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    const Gdiplus::RectF shell{x, y + 28, w, h - 28};
    fill_round_rect(g, shell, 16.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, shell, 16.0f, gp_color(st->pal.border), 1.0f);

    draw_text(g, L"Сотрудники и ученики", {shell.X + 22, shell.Y + 16, 260, 24}, 17.0f, gp_color(st->pal.text_primary), true);
    const Gdiplus::RectF badge{shell.X + 235, shell.Y + 16, 44, 24};
    fill_round_rect(g, badge, 12.0f, gp_color(st->pal.accent, 42));
    draw_text(g, std::to_wstring(st->people.size()), badge, 12.5f, gp_color(st->pal.tag_blue), true, Gdiplus::StringAlignmentCenter);

    draw_button(g, st, {shell.X + shell.Width - 366, shell.Y + 14, 170, 34}, L"+ Сфотать с камеры", "add_person_camera", 0, true);
    draw_button(g, st, {shell.X + shell.Width - 186, shell.Y + 14, 164, 34}, L"+ Из файла фото", "add_person_file", 0);

    const float list_top = shell.Y + 64;
    const float list_h = shell.Height - 80;

    if (st->people.empty()) {
        const Gdiplus::RectF empty_r{shell.X + 22, list_top + 12, shell.Width - 44, 120};
        fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
        stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
        draw_text(g, L"База людей пока пуста. Нажмите «+ Сфотать с камеры» или «+ Из файла фото».", empty_r, 14.0f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
        return;
    }

    const int row_h = 74;
    const int max_scroll = std::max(0, static_cast<int>(st->people.size()) * (row_h + 8) - static_cast<int>(list_h));
    st->scroll_people = std::clamp(st->scroll_people, 0, max_scroll);

    g.SetClip(Gdiplus::RectF{shell.X + 14, list_top, shell.Width - 28, list_h});
    float ry = list_top - static_cast<float>(st->scroll_people);

    for (const auto& p : st->people) {
        if (ry + row_h >= list_top && ry <= list_top + list_h) {
            const bool selected = (st->selected_person_id == p.id);
            const bool hov = is_hovered(st, "select_person", p.id);
            const Gdiplus::RectF row{shell.X + 20, ry, shell.Width - 40, static_cast<float>(row_h)};
            add_hit(st, row, "select_person", p.id);

            fill_round_rect(g, row, 14.0f, gp_color(selected ? st->pal.card_selected : (hov ? st->pal.card_hover : st->pal.window_bg)));
            stroke_round_rect(g, row, 14.0f, gp_color(selected ? st->pal.border_active : st->pal.border), selected ? 1.6f : 1.0f);

            // Реальное фото человека слева (фото -> кто -> где)
            draw_avatar_photo(g, st, p.photo_path, p.name, {row.X + 14, row.Y + 13, 48, 48}, 11.0f);

            // Кто (имя) + Где (группа/отдел) + последний вход / дата добавления
            draw_text(g, utf8_to_wide(p.name), {row.X + 76, row.Y + 12, row.Width - 350, 23}, 15.5f, gp_color(st->pal.text_primary), true);

            const std::wstring t1 = p.photo_count > 0 ? L"FACEID" : L"БЕЗ ФОТО";
            const std::wstring t2 = L"Где: " + utf8_to_wide(p.group);
            const std::wstring t3 = !p.last_seen.empty()
                                        ? ((p.last_action == "Ушёл" ? L"Ушёл в " : L"Зашёл в ") + utf8_to_wide(p.last_seen))
                                        : (L"Добавлен " + utf8_to_wide(format_ru_date(p.added_at)));
            const RgbColor t3_col = !p.last_seen.empty()
                                        ? (p.last_action == "Ушёл" ? st->pal.tag_amber : st->pal.tag_green)
                                        : st->pal.text_muted;
            draw_text(g, t1, {row.X + 76, row.Y + 41, 68, 18}, 11.5f, gp_color(p.photo_count > 0 ? st->pal.tag_green : st->pal.warning), true);
            draw_text(g, L"·  " + t2, {row.X + 146, row.Y + 41, 170, 18}, 11.5f, gp_color(st->pal.tag_blue), false);
            draw_text(g, L"·  " + t3, {row.X + 318, row.Y + 41, 200, 18}, 11.5f, gp_color(t3_col), false);

            // Статус-точка (Внутри / Ушёл / Активен / Выкл) + кнопки действий справа
            RgbColor st_col = st->pal.text_muted;
            std::wstring st_label = L"Выкл";
            if (p.active) {
                if (p.is_inside) {
                    st_col = st->pal.success;
                    st_label = L"Внутри";
                } else if (p.last_action == "Ушёл") {
                    st_col = st->pal.warning;
                    st_label = L"Ушёл";
                } else {
                    st_col = st->pal.tag_blue;
                    st_label = L"Активен";
                }
            }
            Gdiplus::SolidBrush dot(gp_color(st_col));
            g.FillEllipse(&dot, row.X + row.Width - 255, row.Y + 33, 8.0f, 8.0f);
            draw_text(g, st_label, {row.X + row.Width - 242, row.Y + 26, 66, 20}, 12.0f, gp_color(p.is_inside ? st->pal.tag_green : st->pal.text_muted), p.is_inside);

            draw_button(g, st, {row.X + row.Width - 172, row.Y + 21, 76, 32}, p.active ? L"Выкл" : L"Вкл", "toggle_person", p.id);
            draw_button(g, st, {row.X + row.Width - 88, row.Y + 21, 74, 32}, L"Удалить", "delete_person", p.id, false, true);
        }
        ry += row_h + 8;
    }
    g.ResetClip();
}

void render_page_journal(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"ЖУРНАЛ ПРОХОДОВ И АУДИТ-ЛОГ АДМИНИСТРАТОРА", {x, y, 480, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    const Gdiplus::RectF shell{x, y + 28, w, h - 28};
    fill_round_rect(g, shell, 16.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, shell, 16.0f, gp_color(st->pal.border), 1.0f);

    draw_button(g, st, {shell.X + 20, shell.Y + 14, 62, 32}, L"Все", "filter_journal", 0, st->journal_filter == 0);
    draw_button(g, st, {shell.X + 88, shell.Y + 14, 78, 32}, L"Зашли", "filter_journal", 1, st->journal_filter == 1);
    draw_button(g, st, {shell.X + 172, shell.Y + 14, 70, 32}, L"Ушли", "filter_journal", 2, st->journal_filter == 2);
    draw_button(g, st, {shell.X + 248, shell.Y + 14, 108, 32}, L"Неизвестные", "filter_journal", 3, st->journal_filter == 3);
    draw_button(g, st, {shell.X + 362, shell.Y + 14, 102, 32}, L"Аудит-лог", "filter_journal", 4, st->journal_filter == 4);

    // Кнопка массового удаления именно для текущей выбранной категории (от «Все» до «Аудит-лог»)
    const std::wstring clear_lbl =
        (st->journal_filter == 1) ? L"Удалить «Зашли»"
        : (st->journal_filter == 2) ? L"Удалить «Ушли»"
        : (st->journal_filter == 3) ? L"Удалить «Неизв.»"
        : (st->journal_filter == 4) ? L"Очистить аудит"
                                    : L"Удалить всё";
    draw_button(g, st, {shell.X + shell.Width - 294, shell.Y + 14, 146, 32}, clear_lbl, "clear_journal", st->journal_filter, false, true);
    draw_button(g, st, {shell.X + shell.Width - 140, shell.Y + 14, 120, 32}, L"Экспорт CSV", "export_csv", 0, true);

    const float list_top = shell.Y + 62;
    const float list_h = shell.Height - 78;

    if (st->journal_filter == 4) {
        if (st->audit.empty()) {
            const Gdiplus::RectF empty_r{shell.X + 22, list_top + 12, shell.Width - 44, 120};
            fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
            stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
            draw_text(g, L"Аудит-лог администратора пока пуст.", empty_r, 14.0f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
            return;
        }
        const int row_h = 62;
        const int max_scroll = std::max(0, static_cast<int>(st->audit.size()) * (row_h + 8) - static_cast<int>(list_h));
        st->scroll_journal = std::clamp(st->scroll_journal, 0, max_scroll);
        g.SetClip(Gdiplus::RectF{shell.X + 14, list_top, shell.Width - 28, list_h});
        float ry = list_top - static_cast<float>(st->scroll_journal);
        for (const auto& a : st->audit) {
            if (ry + row_h >= list_top && ry <= list_top + list_h) {
                const Gdiplus::RectF row{shell.X + 20, ry, shell.Width - 40, static_cast<float>(row_h)};
                fill_round_rect(g, row, 12.0f, gp_color(st->pal.window_bg));
                stroke_round_rect(g, row, 12.0f, gp_color(st->pal.border), 1.0f);
                const RgbColor dot = (a.badge_type == "danger") ? st->pal.danger : (a.badge_type == "warning" ? st->pal.warning : st->pal.tag_green);
                Gdiplus::SolidBrush dbr(gp_color(dot));
                g.FillEllipse(&dbr, row.X + 16, row.Y + 27, 8.0f, 8.0f);
                draw_text(g, utf8_to_wide(a.action), {row.X + 34, row.Y + 10, row.Width - 285, 22}, 13.5f, gp_color(st->pal.text_primary), true);
                draw_text(g, L"Инициатор: " + utf8_to_wide(a.actor), {row.X + 34, row.Y + 34, row.Width - 285, 18}, 11.5f, gp_color(st->pal.text_muted), false);
                draw_text(g, utf8_to_wide(a.created_at), {row.X + row.Width - 246, row.Y + 20, 146, 22}, 11.5f, gp_color(st->pal.tag_blue), false, Gdiplus::StringAlignmentFar);
                draw_button(g, st, {row.X + row.Width - 90, row.Y + 16, 76, 30}, L"Удалить", "delete_audit_item", a.id, false, true);
            }
            ry += row_h + 8;
        }
        g.ResetClip();
        return;
    }

    std::vector<const JournalItem*> filtered;
    for (const auto& j : st->journal) {
        if (st->journal_filter == 1 && (j.status == "Неизвестный" || j.status == "Ушёл")) continue;
        if (st->journal_filter == 2 && j.status != "Ушёл") continue;
        if (st->journal_filter == 3 && j.status != "Неизвестный") continue;
        filtered.push_back(&j);
    }

    if (filtered.empty()) {
        const Gdiplus::RectF empty_r{shell.X + 22, list_top + 12, shell.Width - 44, 120};
        fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
        stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
        draw_text(g, L"Записей по выбранному фильтру пока нет.", empty_r, 14.0f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
        return;
    }

    const int row_h = 74;
    const int max_scroll = std::max(0, static_cast<int>(filtered.size()) * (row_h + 8) - static_cast<int>(list_h));
    st->scroll_journal = std::clamp(st->scroll_journal, 0, max_scroll);

    g.SetClip(Gdiplus::RectF{shell.X + 14, list_top, shell.Width - 28, list_h});
    float ry = list_top - static_cast<float>(st->scroll_journal);

    for (const auto* item : filtered) {
        if (ry + row_h >= list_top && ry <= list_top + list_h) {
            const bool selected = (st->selected_journal_id == item->id);
            const bool hov = is_hovered(st, "select_journal", item->id);
            const Gdiplus::RectF row{shell.X + 20, ry, shell.Width - 40, static_cast<float>(row_h)};
            add_hit(st, row, "select_journal", item->id);

            fill_round_rect(g, row, 14.0f, gp_color(selected ? st->pal.card_selected : (hov ? st->pal.card_hover : st->pal.window_bg)));
            stroke_round_rect(g, row, 14.0f, gp_color(selected ? st->pal.border_active : st->pal.border), selected ? 1.6f : 1.0f);

            draw_avatar_photo(g, st, item->photo_path, item->name, {row.X + 14, row.Y + 13, 48, 48}, 11.0f);
            draw_text(g, utf8_to_wide(item->name), {row.X + 76, row.Y + 12, row.Width - 310, 23}, 15.0f, gp_color(st->pal.text_primary), true);

            const bool is_unknown = (item->status == "Неизвестный");
            const bool is_exit = (item->status == "Ушёл");
            const std::wstring entry_tag = is_unknown
                                               ? (L"НЕИЗВЕСТНЫЙ · " + utf8_to_wide(item->time))
                                               : (is_exit
                                                      ? (L"УШЁЛ в " + utf8_to_wide(item->time))
                                                      : (L"ЗАШЁЛ в " + utf8_to_wide(item->time)));
            const RgbColor entry_col = is_unknown ? st->pal.danger : (is_exit ? st->pal.tag_amber : st->pal.tag_green);
            const std::string camera_label = item->camera_label.empty() ? item->camera_id : item->camera_label;
            const std::wstring where_tag = L"·  " + utf8_to_wide(item->group + " (" + camera_label + ")");
            const std::wstring date_tag = L"·  " + utf8_to_wide(format_ru_date(item->date));

            draw_text(g, entry_tag, {row.X + 76, row.Y + 41, 160, 18}, 11.5f, gp_color(entry_col), true);
            draw_text(g, where_tag, {row.X + 238, row.Y + 41, 200, 18}, 11.5f, gp_color(st->pal.tag_blue), false);
            draw_text(g, date_tag, {row.X + 440, row.Y + 41, 108, 18}, 11.5f, gp_color(st->pal.text_muted), false);

            const RgbColor dot_col = is_unknown ? st->pal.danger : (is_exit ? st->pal.warning : st->pal.success);
            Gdiplus::SolidBrush dot_br(gp_color(dot_col));
            g.FillEllipse(&dot_br, row.X + row.Width - 220, row.Y + 33, 8.0f, 8.0f);
            const std::wstring metric = !is_unknown
                                            ? (std::to_wstring(item->confidence_pct) + L"% · " + std::to_wstring(item->latency_ms) + L"ms")
                                            : (L"n/a · " + std::to_wstring(item->latency_ms) + L"ms");
            draw_text(g, metric, {row.X + row.Width - 206, row.Y + 26, 108, 22}, 11.5f, gp_color(st->pal.text_muted), false);

            // Индивидуальная кнопка удаления каждой записи в любой категории журнала
            draw_button(g, st, {row.X + row.Width - 92, row.Y + 21, 78, 32}, L"Удалить", "delete_journal_item", item->id, false, true);
        }
        ry += row_h + 8;
    }
    g.ResetClip();
}

void render_page_accounts(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"АККАУНТЫ ВЕБ-ПОРТАЛА (RBAC · ПРИНЦИП НАИМЕНЬШИХ ПРИВИЛЕГИЙ)", {x, y, w, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    const Gdiplus::RectF shell{x, y + 28, w, h - 28};
    fill_round_rect(g, shell, 16.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, shell, 16.0f, gp_color(st->pal.border), 1.0f);

    draw_text(g, L"Пользователи и конструктор динамических ролей", {shell.X + 22, shell.Y + 14, 520, 24}, 16.5f, gp_color(st->pal.text_primary), true);
    draw_text(g, L"Создавайте роли, задавайте права и назначайте их пользователям без фиксированного списка.", {shell.X + 22, shell.Y + 38, shell.Width - 160, 18}, 12.0f, gp_color(st->pal.text_muted));
    draw_text(g, utf8_to_wide("Роли: " + (st->roles_summary.empty() ? std::string("загрузка каталога...") : st->roles_summary)), {shell.X + 22, shell.Y + 56, shell.Width - 44, 18}, 10.5f, gp_color(st->pal.tag_blue));
    draw_button(g, st, {shell.X + shell.Width - 390, shell.Y + 16, 132, 32}, L"+ Создать / изменить", "create_role", 0, true);
    draw_button(g, st, {shell.X + shell.Width - 250, shell.Y + 16, 118, 32}, L"Удалить роль", "delete_role_prompt", 0, false, true);
    draw_button(g, st, {shell.X + shell.Width - 124, shell.Y + 16, 102, 32}, L"Обновить", "refresh_accounts", 0);

    const float list_top = shell.Y + 84;
    const float list_h = shell.Height - 98;

    if (st->accounts.empty()) {
        const Gdiplus::RectF empty_r{shell.X + 22, list_top + 12, shell.Width - 44, 120};
        fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
        stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
        draw_text(g, L"Заявок и аккаунтов сайта пока нет. Сотрудники могут подать заявку на login.html.", empty_r, 13.5f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
        return;
    }

    const int row_h = 100;
    const int max_scroll = std::max(0, static_cast<int>(st->accounts.size()) * (row_h + 8) - static_cast<int>(list_h));
    st->scroll_accounts = std::clamp(st->scroll_accounts, 0, max_scroll);
    g.SetClip(Gdiplus::RectF{shell.X + 14, list_top, shell.Width - 28, list_h});
    float ry = list_top - static_cast<float>(st->scroll_accounts);

    for (const auto& u : st->accounts) {
        if (ry + row_h >= list_top && ry <= list_top + list_h) {
            const bool is_pending = (u.account_status == "pending");
            const bool is_blocked = (u.account_status == "blocked");
            const bool is_declined = (u.account_status == "declined");
            const Gdiplus::RectF row{shell.X + 20, ry, shell.Width - 40, static_cast<float>(row_h)};
            fill_round_rect(g, row, 14.0f, gp_color(is_pending ? st->pal.card_selected : st->pal.window_bg));
            stroke_round_rect(g, row, 14.0f, gp_color(is_pending ? st->pal.warning : st->pal.border), is_pending ? 1.5f : 1.0f);

            const std::wstring status_txt = is_pending ? L"ОЖИДАЕТ" : (is_declined ? L"ОТКЛОНЕНА" : (is_blocked ? L"БЛОК" : L"АКТИВЕН"));
            const RgbColor status_col = (is_pending || is_declined) ? st->pal.warning : (is_blocked ? st->pal.danger : st->pal.tag_green);
            draw_text(g, utf8_to_wide(u.name + "  (" + u.email + ")"), {row.X + 16, row.Y + 10, row.Width - 130, 22}, 14.5f, gp_color(st->pal.text_primary), true);
            draw_text(g, status_txt, {row.X + row.Width - 110, row.Y + 10, 94, 20}, 11.5f, gp_color(status_col), true, Gdiplus::StringAlignmentFar);

            const std::wstring meta = L"Роль: " + utf8_to_wide(u.role_label.empty() ? u.role : u.role_label) +
                                      L"  ·  Желаемая роль: " + utf8_to_wide(u.requested_role_label.empty() ? u.requested_role : u.requested_role_label);
            draw_text(g, meta, {row.X + 16, row.Y + 34, 340, 18}, 11.5f, gp_color(st->pal.tag_blue));

            std::string requested_summary;
            for (const auto& permission : u.requested_permissions) {
                if (!requested_summary.empty()) requested_summary += " · ";
                requested_summary += permission;
            }
            if (requested_summary.empty()) requested_summary = "Разрешения не запрошены";
            draw_text(g, utf8_to_wide("Запрошенные права: " + requested_summary),
                      {row.X + 16, row.Y + 53, row.Width - 280, 17}, 10.0f, gp_color(st->pal.text_muted));
            // Роль выбирается администратором из динамического каталога Control Plane.
            const float by = row.Y + 68;
            draw_button(g, st, {row.X + row.Width - 238, by, 112, 28}, L"Назначить роль", "assign_role", u.id, false, true);
            if (is_pending)
                draw_button(g, st, {row.X + row.Width - 118, by, 54, 28}, L"Откл.", "decline_account", u.id, false, true);
            else
                draw_button(g, st, {row.X + row.Width - 118, by, 54, 28}, L"Блок", "block_account", u.id);
            draw_button(g, st, {row.X + row.Width - 58, by, 54, 28}, L"Удал.", "delete_account", u.id, false, true);
        }
        ry += row_h + 8;
    }
    g.ResetClip();
}

void render_page_cameras(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"УПРАВЛЕНИЕ КАМЕРАМИ И ЗОНАМИ (ТОЛЬКО CONTROL PLANE)", {x, y, w, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    const Gdiplus::RectF shell{x, y + 28, w, h - 28};
    fill_round_rect(g, shell, 16.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, shell, 16.0f, gp_color(st->pal.border), 1.0f);

    draw_text(g, L"Подключённые камеры СКУД", {shell.X + 22, shell.Y + 14, 340, 24}, 16.5f, gp_color(st->pal.text_primary), true);
    draw_text(g, L"Веб-сайт только читает этот список — добавить или удалить камеру можно лишь здесь.", {shell.X + 22, shell.Y + 38, shell.Width - 240, 18}, 12.0f, gp_color(st->pal.text_muted));
    draw_button(g, st, {shell.X + shell.Width - 200, shell.Y + 16, 178, 34}, L"+ Добавить камеру", "add_camera", 0, true);

    const float list_top = shell.Y + 68;
    const float list_h = shell.Height - 82;

    if (st->cameras.empty()) {
        const Gdiplus::RectF empty_r{shell.X + 22, list_top + 12, shell.Width - 44, 120};
        fill_round_rect(g, empty_r, 12.0f, gp_color(st->pal.window_bg));
        stroke_round_rect(g, empty_r, 12.0f, gp_color(st->pal.border));
        draw_text(g, L"Список камер пуст. Нажмите «+ Добавить камеру».", empty_r, 13.5f, gp_color(st->pal.text_muted), false, Gdiplus::StringAlignmentCenter);
        return;
    }

    const int row_h = 72;
    const int max_scroll = std::max(0, static_cast<int>(st->cameras.size()) * (row_h + 8) - static_cast<int>(list_h));
    st->scroll_cameras = std::clamp(st->scroll_cameras, 0, max_scroll);
    g.SetClip(Gdiplus::RectF{shell.X + 14, list_top, shell.Width - 28, list_h});
    float ry = list_top - static_cast<float>(st->scroll_cameras);

    for (const auto& cam : st->cameras) {
        if (ry + row_h >= list_top && ry <= list_top + list_h) {
            const Gdiplus::RectF row{shell.X + 20, ry, shell.Width - 40, static_cast<float>(row_h)};
            const bool is_selected_cam = (cam.source == std::to_string(st->cfg.camera_index));
            fill_round_rect(g, row, 14.0f, gp_color(cam.running ? st->pal.card_selected : st->pal.window_bg));
            stroke_round_rect(g, row, 14.0f, gp_color(cam.running ? st->pal.border_active : st->pal.border), cam.running ? 1.5f : 1.0f);

            draw_text(g, utf8_to_wide(cam.name), {row.X + 18, row.Y + 12, row.Width - 285, 22}, 15.0f, gp_color(st->pal.text_primary), true);
            const std::wstring info = L"Зона: " + utf8_to_wide(cam.zone) + L"   ·   Источник: " + utf8_to_wide(cam.source) +
                                      (cam.connecting ? L"   ·   ПОДКЛЮЧАЕТСЯ" : (cam.running ? L"   ·   ПОДКЛЮЧЕНА" : L"   ·   ОТКЛЮЧЕНА"));
            draw_text(g, info, {row.X + 18, row.Y + 38, row.Width - 285, 18}, 12.0f, gp_color(cam.running ? st->pal.tag_green : st->pal.tag_blue));

            draw_button(g, st, {row.X + row.Width - 340, row.Y + 20, 64, 32},
                        is_selected_cam ? L"Выбрана" : L"Выбрать", "select_camera_item", cam.id, is_selected_cam);
            draw_button(g, st, {row.X + row.Width - 266, row.Y + 20, 70, 32}, L"Настройки", "camera_settings", cam.id);
            draw_button(g, st, {row.X + row.Width - 186, row.Y + 20, 92, 32},
                        cam.running ? L"Отключить" : L"Подключить",
                        cam.running ? "disconnect_camera" : "connect_camera", cam.id, false, cam.running);
            draw_button(g, st, {row.X + row.Width - 82, row.Y + 20, 66, 32}, L"Удалить", "delete_camera", cam.id, false, true);
        }
        ry += row_h + 8;
    }
    g.ResetClip();
}

void render_page_system(Gdiplus::Graphics& g, AppState* st, float x, float y, float w, float h) {
    draw_text(g, L"СИСТЕМА, СЕКРЕТЫ 152-ФЗ, БАЗА ДАННЫХ И МОНИТОРИНГ", {x, y, w, 22}, 11.5f, gp_color(st->pal.text_muted), true);

    float cy = y + 26;

    // Карточка 1: Веб-портал (Data Plane), режим доступа (Локально / Для всех) + CPU/RAM + Бэкап
    const Gdiplus::RectF c1{x, cy, w, 102};
    fill_round_rect(g, c1, 14.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, c1, 14.0f, gp_color(st->pal.border));
    draw_text(g, L"Веб-портал для сотрудников (Data Plane) и режим доступа", {c1.X + 18, c1.Y + 10, 460, 22}, 15.0f, gp_color(st->pal.text_primary), true);

    const std::wstring health_line =
        L"CPU: " + std::to_wstring(static_cast<int>(std::round(st->cpu_pct))) + L"%  ·  RAM: " +
        std::to_wstring(st->ram_used_mb) + L"/" + std::to_wstring(st->ram_total_mb) + L" МБ  ·  Диск: " +
        std::to_wstring(static_cast<int>(std::round(st->disk_free_gb))) + L" ГБ  ·  Бэкапов: " +
        std::to_wstring(st->backups_count);
    draw_text(g, health_line, {c1.X + c1.Width - 410, c1.Y + 12, 392, 18}, 11.5f, gp_color(st->pal.tag_blue), false, Gdiplus::StringAlignmentFar);

    const bool is_public = (st->web_mode == "public");
    const std::wstring fw_note = st->web_firewall_open ? L"Порт открыт" : L"Нажмите «Порт Wi-Fi»";
    const std::wstring web_line =
        st->web_running
            ? (is_public
                   ? (L"ДЛЯ ВСЕХ (сеть / внешние): " + utf8_to_wide(st->web_network_url) + L"  ·  " + fw_note + L" · Автономно")
                   : (L"ОДНА Wi-Fi СЕТЬ: " + utf8_to_wide(st->web_network_url) + L"  ·  " + fw_note + L" · Только ваш Wi-Fi"))
            : (is_public
                   ? (L"Режим «Для всех» (" + utf8_to_wide(st->web_network_url) + L") — нажмите «Включить сайт»")
                   : (L"Режим «Одна Wi-Fi сеть» (" + utf8_to_wide(st->web_network_url) + L") — нажмите «Включить сайт»"));
    draw_text(g, web_line, {c1.X + 18, c1.Y + 35, c1.Width - 36, 18}, 11.5f, gp_color(st->web_running ? st->pal.tag_green : st->pal.text_muted));

    draw_button(g, st, {c1.X + 18, c1.Y + 60, 142, 30}, L"Одна Wi-Fi сеть", "set_web_lan", 0, !is_public);
    draw_button(g, st, {c1.X + 166, c1.Y + 60, 140, 30}, L"Для всех (сеть)", "set_web_public", 0, is_public);
    draw_button(g, st, {c1.X + 312, c1.Y + 60, 114, 30}, st->web_firewall_open ? L"Порт Wi-Fi ✓" : L"Порт Wi-Fi", "open_wifi_firewall", 0, st->web_firewall_open);
    draw_button(g, st, {c1.X + c1.Width - 294, c1.Y + 60, 162, 30}, st->web_running ? L"Выключить сайт" : L"Включить сайт", "web_toggle", 0, !st->web_running, st->web_running);
    draw_button(g, st, {c1.X + c1.Width - 124, c1.Y + 60, 106, 30}, L"Бэкап БД", "backup_db", 0, true);
    cy += 110;

    // Карточка 2: Хранилище базы данных (отображается строго активная БД без лишних упоминаний других провайдеров)
    const Gdiplus::RectF c2{x, cy, w, 94};
    fill_round_rect(g, c2, 14.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, c2, 14.0f, gp_color(st->pal.border));

    std::wstring db_title = L"Хранилище базы данных (Локальная SQLite)";
    std::wstring db_sub;
    RgbColor db_sub_col = st->pal.text_muted;
    if (st->db_backend == "yandex_ydb") {
        db_title = L"Хранилище базы данных (Yandex Cloud YDB · sql-base-face-id)";
        if (!st->vault.ydb_sa_id.empty()) {
            db_sub = L"Активно: Yandex YDB (sql-base-face-id)  ·  Ключ SA: " + utf8_to_wide(st->vault.ydb_sa_id) + L" (автообновление навсегда)";
            db_sub_col = st->pal.tag_green;
        } else if (st->vault.ydb_auth_configured) {
            db_sub = L"Активно: Yandex YDB (sql-base-face-id)  ·  Доступ настроен (" + utf8_to_wide(st->vault.ydb_database) + L")";
            db_sub_col = st->pal.tag_green;
        } else {
            db_sub = L"Активно: Yandex YDB (sql-base-face-id)  ·  Нажмите «Ключ JSON...» и выберите key.json";
            db_sub_col = st->pal.warning;
        }
    } else if (st->db_backend == "postgresql") {
        db_title = L"Хранилище базы данных (PostgreSQL)";
        db_sub = L"Активно: PostgreSQL (" + (st->vault.database_url_masked.empty() ? L"не задан DATABASE_URL" : utf8_to_wide(st->vault.database_url_masked)) + L")";
        db_sub_col = st->pal.tag_blue;
    } else {
        db_title = L"Хранилище базы данных (Локальная SQLite)";
        db_sub = L"Активно: Локальная SQLite (backend/data/cerberus.db — работает автономно без облака)";
        db_sub_col = st->pal.tag_green;
    }
    draw_text(g, db_title, {c2.X + 18, c2.Y + 10, 560, 22}, 15.0f, gp_color(st->pal.text_primary), true);
    draw_text(g, db_sub, {c2.X + 18, c2.Y + 34, c2.Width - 36, 18}, 11.5f, gp_color(db_sub_col));

    draw_button(g, st, {c2.X + 18, c2.Y + 56, 152, 28}, L"Yandex YDB (РФ)", "set_db_ydb", 0, st->db_backend == "yandex_ydb");
    draw_button(g, st, {c2.X + 178, c2.Y + 56, 96, 28}, L"SQLite", "set_db_sqlite", 0, st->db_backend == "sqlite");
    draw_button(g, st, {c2.X + 282, c2.Y + 56, 114, 28}, L"PostgreSQL", "set_db_pg", 0, st->db_backend == "postgresql");
    if (st->db_backend == "yandex_ydb") {
        draw_button(g, st, {c2.X + c2.Width - 374, c2.Y + 56, 134, 28}, L"Ключ JSON...", "config_cloud_db", 0);
        draw_button(g, st, {c2.X + c2.Width - 232, c2.Y + 56, 98, 28}, L"Тест БД", "test_db", 0);
        draw_button(g, st, {c2.X + c2.Width - 126, c2.Y + 56, 108, 28}, L"Синхр. БД", "sync_cloud_db", 0, true);
    } else if (st->db_backend == "postgresql") {
        draw_button(g, st, {c2.X + c2.Width - 374, c2.Y + 56, 134, 28}, L"Настроить PG", "config_cloud_db", 0);
        draw_button(g, st, {c2.X + c2.Width - 232, c2.Y + 56, 98, 28}, L"Тест БД", "test_db", 0);
        draw_button(g, st, {c2.X + c2.Width - 126, c2.Y + 56, 108, 28}, L"Синхр. БД", "sync_cloud_db", 0, true);
    } else {
        draw_button(g, st, {c2.X + c2.Width - 134, c2.Y + 56, 116, 28}, L"Тест SQLite", "test_db", 0, true);
    }
    cy += 102;

    // Карточка 3: Секреты 152-ФЗ (AES-256 / HMAC) + Порог ML + OpenCV/Flask
    const Gdiplus::RectF c3{x, cy, w, 92};
    fill_round_rect(g, c3, 14.0f, gp_color(st->pal.card_bg));
    stroke_round_rect(g, c3, 14.0f, gp_color(st->pal.border));
    draw_text(g, L"Хранилище секретов (.env) и Python ML-движок", {c3.X + 18, c3.Y + 10, 420, 22}, 15.0f, gp_color(st->pal.text_primary), true);

    const std::wstring vault_line =
        L"AES-256: " + std::wstring(st->vault.aes_configured ? utf8_to_wide(st->vault.aes_masked) : L"не задан") +
        L"   ·   HMAC: " + std::wstring(st->vault.hmac_configured ? utf8_to_wide(st->vault.hmac_masked) : L"не задан") +
        L"   ·   OpenCV: " + std::wstring(st->cv2_ok ? L"OK" : L"НЕТ") +
        L"   ·   Порог: " + std::to_wstring(st->cfg.threshold_pct) + L"%";
    draw_text(g, vault_line, {c3.X + 18, c3.Y + 33, c3.Width - 36, 18}, 11.5f, gp_color(st->vault.aes_configured ? st->pal.tag_green : st->pal.warning));

    draw_button(g, st, {c3.X + 18, c3.Y + 54, 128, 28}, L"Ключ AES-256", "rotate_aes_key", 0);
    draw_button(g, st, {c3.X + 154, c3.Y + 54, 118, 28}, L"Ключ HMAC", "rotate_hmac_key", 0);
    draw_button(g, st, {c3.X + 280, c3.Y + 54, 34, 28}, L"-", "thr_dec", 0);
    draw_button(g, st, {c3.X + 320, c3.Y + 54, 34, 28}, L"+", "thr_inc", 0);
    draw_button(g, st, {c3.X + c3.Width - 350, c3.Y + 54, 116, 28}, st->cfg.theme == ThemeMode::Dark ? L"Светлая" : L"Тёмная", "toggle_theme", 0);
    draw_button(g, st, {c3.X + c3.Width - 226, c3.Y + 54, 98, 28}, L"Рестарт", "restart_worker", 0);
    draw_button(g, st, {c3.X + c3.Width - 120, c3.Y + 54, 102, 28}, st->installing_deps ? L"Ждите..." : L"Пакеты", "install_deps", 0, true);
    cy += 100;

    // Карточка 4: Живой лог консоли администратора
    const float log_h = std::max(100.0f, y + h - cy);
    const Gdiplus::RectF c4{x, cy, w, log_h};
    fill_round_rect(g, c4, 14.0f, gp_color(st->pal.log_bg));
    stroke_round_rect(g, c4, 14.0f, gp_color(st->pal.border));
    draw_text(g, L"СИСТЕМНЫЙ ЖУРНАЛ CONTROL PLANE", {c4.X + 16, c4.Y + 10, 320, 18}, 10.5f, gp_color(st->pal.text_muted), true);

    const int max_lines = std::max(3, static_cast<int>((log_h - 36) / 18));
    const size_t start_idx = st->logs.size() > static_cast<size_t>(max_lines) ? st->logs.size() - static_cast<size_t>(max_lines) : 0;
    float ly = c4.Y + 30;
    for (size_t i = start_idx; i < st->logs.size(); ++i) {
        draw_text(g, utf8_to_wide(st->logs[i]), {c4.X + 16, ly, c4.Width - 32, 18}, 12.0f, gp_color(st->pal.log_text), false, Gdiplus::StringAlignmentNear, Gdiplus::StringAlignmentCenter, L"Consolas");
        ly += 18;
    }
}

void render_frame(AppState* st, HDC screen_dc, int phys_width, int phys_height) {
    HDC mem_dc = CreateCompatibleDC(screen_dc);
    HBITMAP mem_bmp = CreateCompatibleBitmap(screen_dc, phys_width, phys_height);
    HGDIOBJ old_bmp = SelectObject(mem_dc, mem_bmp);

    const float s = (st->dpi_scale >= 0.75f && st->dpi_scale <= 5.0f) ? st->dpi_scale : 1.0f;
    const float width = static_cast<float>(phys_width) / s;
    const float height = static_cast<float>(phys_height) / s;

    Gdiplus::Graphics g(mem_dc);
    g.SetSmoothingMode(Gdiplus::SmoothingModeHighQuality);
    g.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
    g.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
    g.SetCompositingQuality(Gdiplus::CompositingQualityHighQuality);
    g.SetTextRenderingHint(Gdiplus::TextRenderingHintClearTypeGridFit);
    g.ScaleTransform(s, s);

    st->hits.clear();

    // 1. Базовый фон окна (рисуется прямо в нативных физических пикселях 2K/4K без мыльного растяжения!)
    Gdiplus::SolidBrush bg_br(gp_color(st->pal.window_bg));
    g.FillRectangle(&bg_br, 0.0f, 0.0f, width, height);

    // 2. Кастомная верхняя панель (Titlebar, 44 DIP — как «INCY v3.9.1» на референсе!)
    const float tb_h = 44.0f;
    Gdiplus::SolidBrush tb_br(gp_color(st->pal.titlebar_bg));
    g.FillRectangle(&tb_br, 0.0f, 0.0f, width, tb_h);
    Gdiplus::Pen sep_pen(gp_color(st->pal.border), 1.0f);
    g.DrawLine(&sep_pen, 0.0f, tb_h, width, tb_h);

    draw_text(g, L"FACE", {16, 0, 56, tb_h}, 15.0f, gp_color(st->pal.tag_blue), true);
    draw_text(g, L"v5.0 · Control Plane", {64, 1, 148, tb_h}, 12.5f, gp_color(st->pal.text_muted), false);
    const wchar_t* page_title = L"·  Главная";
    if (st->page == PageId::People) page_title = L"·  База людей";
    else if (st->page == PageId::Journal) page_title = L"·  Журнал и Аудит";
    else if (st->page == PageId::Accounts) page_title = L"·  Аккаунты RBAC";
    else if (st->page == PageId::Cameras) page_title = L"·  Камеры и Зоны";
    else if (st->page == PageId::System) page_title = L"·  Система, Секреты и БД";
    draw_text(g, page_title, {212, 1, 240, tb_h}, 12.5f, gp_color(st->pal.text_muted), false);

    // Кнопки окна справа (—  □  ×)
    const float wb_w = 46.0f;
    const Gdiplus::RectF r_min{width - wb_w * 3, 0, wb_w, tb_h};
    const Gdiplus::RectF r_max{width - wb_w * 2, 0, wb_w, tb_h};
    const Gdiplus::RectF r_cls{width - wb_w * 1, 0, wb_w, tb_h};
    add_hit(st, r_min, "win_min");
    add_hit(st, r_max, "win_max");
    add_hit(st, r_cls, "win_close");

    if (is_hovered(st, "win_min")) {
        Gdiplus::SolidBrush hbr(gp_color(st->pal.card_hover));
        g.FillRectangle(&hbr, r_min);
    }
    if (is_hovered(st, "win_max")) {
        Gdiplus::SolidBrush hbr(gp_color(st->pal.card_hover));
        g.FillRectangle(&hbr, r_max);
    }
    if (is_hovered(st, "win_close")) {
        Gdiplus::SolidBrush hbr(gp_color(st->pal.danger));
        g.FillRectangle(&hbr, r_cls);
    }

    Gdiplus::Pen wc_pen(gp_color(st->pal.text_primary), 1.4f);
    g.DrawLine(&wc_pen, r_min.X + 17, r_min.Y + 22, r_min.X + 29, r_min.Y + 22);
    g.DrawRectangle(&wc_pen, r_max.X + 18, r_max.Y + 17, 10.0f, 10.0f);
    Gdiplus::Pen cls_pen(is_hovered(st, "win_close") ? Gdiplus::Color(255, 255, 255, 255) : gp_color(st->pal.text_primary), 1.5f);
    g.DrawLine(&cls_pen, r_cls.X + 18, r_cls.Y + 17, r_cls.X + 28, r_cls.Y + 27);
    g.DrawLine(&cls_pen, r_cls.X + 28, r_cls.Y + 17, r_cls.X + 18, r_cls.Y + 27);

    // 3. Левая узкая панель навигации (68 DIP)
    const float sb_w = 68.0f;
    Gdiplus::SolidBrush sb_br(gp_color(st->pal.sidebar_bg));
    g.FillRectangle(&sb_br, 0.0f, tb_h, sb_w, height - tb_h);
    g.DrawLine(&sep_pen, sb_w, tb_h, sb_w, height);

    const Gdiplus::RectF brand_r{13.0f, tb_h + 14.0f, 42.0f, 42.0f};
    fill_round_rect(g, brand_r, 12.0f, gp_color(st->pal.brand_badge));
    draw_text(g, L"FA", brand_r, 17.0f, gp_color(st->pal.brand_text), true, Gdiplus::StringAlignmentCenter);

    // 6 кнопок-страниц Control Plane в сайдбаре
    const float nav_start_y = tb_h + 74.0f;
    for (int i = 0; i < 6; ++i) {
        const Gdiplus::RectF nr{11.0f, nav_start_y + i * 52.0f, 46.0f, 44.0f};
        add_hit(st, nr, "nav_page", i);
        const bool active = (static_cast<int>(st->page) == i);
        const bool hov = is_hovered(st, "nav_page", i);
        if (active) {
            fill_round_rect(g, nr, 12.0f, gp_color(st->pal.card_hover));
            stroke_round_rect(g, nr, 12.0f, gp_color(st->pal.border_active, 110), 1.0f);
        } else if (hov) {
            fill_round_rect(g, nr, 12.0f, gp_color(st->pal.card_hover, 150));
        }

        const Gdiplus::Color icon_col = active ? gp_color(st->pal.tag_blue) : gp_color(st->pal.text_muted);
        const float cx = nr.X + nr.Width * 0.5f;
        const float cy = nr.Y + nr.Height * 0.5f;
        if (i == 0) draw_icon_shield(g, cx, cy, icon_col);
        else if (i == 1) draw_icon_users(g, cx, cy, icon_col);
        else if (i == 2) draw_icon_journal(g, cx, cy, icon_col);
        else if (i == 3) {
            draw_icon_key(g, cx, cy, icon_col);
            if (st->pending_accounts > 0) {
                Gdiplus::SolidBrush dot_br(gp_color(st->pal.warning));
                g.FillEllipse(&dot_br, nr.X + nr.Width - 11.0f, nr.Y + 5.0f, 8.0f, 8.0f);
            }
        } else if (i == 4) draw_icon_camera(g, cx, cy, icon_col);
        else draw_icon_gear(g, cx, cy, icon_col);
    }

    // Кнопка быстрого переключения темы внизу левого сайдбара
    const Gdiplus::RectF theme_r{11.0f, height - 62.0f, 46.0f, 46.0f};
    add_hit(st, theme_r, "toggle_theme");
    const bool theme_hov = is_hovered(st, "toggle_theme");
    if (theme_hov) {
        fill_round_rect(g, theme_r, 12.0f, gp_color(st->pal.card_hover));
    }
    draw_icon_theme(
        g,
        theme_r.X + 23.0f,
        theme_r.Y + 23.0f,
        st->cfg.theme == ThemeMode::Dark,
        gp_color(st->pal.tag_amber),
        gp_color(theme_hov ? st->pal.card_hover : st->pal.sidebar_bg));

    // 4. Основная область активной страницы
    const float cx = sb_w + 22.0f;
    const float cy = tb_h + 18.0f;
    const float cw = width - sb_w - 44.0f;
    const float ch = height - tb_h - 36.0f;

    switch (st->page) {
        case PageId::Home:
            render_page_home(g, st, cx, cy, cw, ch);
            break;
        case PageId::People:
            render_page_people(g, st, cx, cy, cw, ch);
            break;
        case PageId::Journal:
            render_page_journal(g, st, cx, cy, cw, ch);
            break;
        case PageId::Accounts:
            render_page_accounts(g, st, cx, cy, cw, ch);
            break;
        case PageId::Cameras:
            render_page_cameras(g, st, cx, cy, cw, ch);
            break;
        case PageId::System:
            render_page_system(g, st, cx, cy, cw, ch);
            break;
    }

    // 5. Плавный Toast поверх интерфейса
    if (st->toast_visible && !st->toast_text.empty()) {
        const float tw = std::min(460.0f, cw);
        const Gdiplus::RectF tr{width - tw - 24.0f, height - 60.0f, tw, 40.0f};
        RgbColor accent_col = st->pal.accent;
        if (st->toast_kind == "success") accent_col = st->pal.success;
        else if (st->toast_kind == "error") accent_col = st->pal.danger;
        else if (st->toast_kind == "warning") accent_col = st->pal.warning;

        fill_round_rect(g, tr, 10.0f, gp_color(st->pal.card_selected, 245));
        stroke_round_rect(g, tr, 10.0f, gp_color(accent_col), 1.4f);
        draw_text(g, utf8_to_wide(st->toast_text), {tr.X + 14, tr.Y, tr.Width - 28, tr.Height}, 13.0f, gp_color(st->pal.text_primary), false);
    }

    // Внешняя тонкая рамка окна
    Gdiplus::Pen win_brd(gp_color(st->pal.border), 1.0f / s);
    g.DrawRectangle(&win_brd, 0.5f / s, 0.5f / s, width - 1.0f / s, height - 1.0f / s);

    BitBlt(screen_dc, 0, 0, phys_width, phys_height, mem_dc, 0, 0, SRCCOPY);
    SelectObject(mem_dc, old_bmp);
    DeleteObject(mem_bmp);
    DeleteDC(mem_dc);
}

// --- Обработка событий от Python ML-воркера ---

void handle_worker_json(AppState* st, const std::string& json_line) {
    const std::string ev = json_get_string(json_line, "event");
    if (ev.empty()) {
        push_log(st, json_line);
        return;
    }

    if (ev == "log") {
        push_log(st, json_get_string(json_line, "message"));
    } else if (ev == "status") {
        st->worker_ready = true;
        st->python_exe = json_get_string(json_line, "python_exe", st->python_exe);
        st->python_version = json_get_string(json_line, "python_version");
        st->cv2_ok = json_get_bool(json_line, "cv2_ok", false);
        st->ml_ok = json_get_bool(json_line, "ml_ok", false);
        st->ml_module = json_get_string(json_line, "ml_module", "none");
        st->camera_running = json_get_bool(json_line, "camera_running", false);
        st->people_count = json_get_int(json_line, "people_count", st->people_count);
        st->inside_count = json_get_int(json_line, "inside_count", st->inside_count);
        st->today_visits = json_get_int(json_line, "today_visits", st->today_visits);
        st->pending_accounts = json_get_int(json_line, "pending_accounts", st->pending_accounts);
        st->web_running = json_get_bool(json_line, "web_running", st->web_running);
        st->web_url = json_get_string(json_line, "web_url", st->web_url);
        st->web_mode = json_get_string(json_line, "web_mode", st->web_mode);
        st->web_local_url = json_get_string(json_line, "web_local_url", st->web_local_url);
        st->web_network_url = json_get_string(json_line, "web_network_url", st->web_network_url);
        st->web_port = std::clamp(json_get_int(json_line, "web_port", st->web_port), 1, 65535);
        st->web_firewall_open = json_get_bool(json_line, "web_firewall_open", st->web_firewall_open);
        st->db_backend = json_get_string(json_line, "db_backend", st->db_backend);
        st->cpu_pct = json_get_double(json_line, "cpu_pct", st->cpu_pct);
        st->ram_pct = json_get_double(json_line, "ram_pct", st->ram_pct);
        st->ram_used_mb = json_get_int(json_line, "ram_used_mb", st->ram_used_mb);
        st->ram_total_mb = json_get_int(json_line, "ram_total_mb", st->ram_total_mb);
        st->disk_free_gb = json_get_double(json_line, "disk_free_gb", st->disk_free_gb);
    } else if (ev == "people_list") {
        st->people.clear();
        int inside = 0;
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            PersonItem p;
            p.id = json_get_int(obj, "id");
            p.name = json_get_string(obj, "name");
            p.group = json_get_string(obj, "group", "Общая");
            p.active = json_get_bool(obj, "active", true);
            p.photo_count = json_get_int(obj, "photo_count", 0);
            p.photo_path = json_get_string(obj, "photo_path");
            p.added_at = json_get_string(obj, "added_at");
            p.last_seen = json_get_string(obj, "last_seen");
            p.is_inside = json_get_bool(obj, "is_inside", false);
            p.last_action = json_get_string(obj, "last_action");
            if (p.is_inside) ++inside;
            st->people.push_back(std::move(p));
        }
        st->people_count = static_cast<int>(st->people.size());
        st->inside_count = inside;
    } else if (ev == "journal_list") {
        st->journal.clear();
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            JournalItem j;
            j.id = json_get_int(obj, "id");
            j.name = json_get_string(obj, "name");
            j.group = json_get_string(obj, "group");
            j.date = json_get_string(obj, "date");
            j.time = json_get_string(obj, "time");
            j.status = json_get_string(obj, "status");
            j.confidence_pct = json_get_int(obj, "confidence_pct");
            j.latency_ms = json_get_int(obj, "latency_ms");
            j.camera_id = json_get_string(obj, "camera_id", "0");
            j.camera_label = json_get_string(obj, "camera_label", j.camera_id);
            j.photo_path = json_get_string(obj, "photo_path");
            st->journal.push_back(std::move(j));
        }
    } else if (ev == "roles_list") {
        st->roles_summary.clear();
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            const std::string name = json_get_string(obj, "name");
            const std::string label = json_get_string(obj, "label", name);
            if (!st->roles_summary.empty()) st->roles_summary += " · ";
            st->roles_summary += name + " — " + label;
        }
    } else if (ev == "accounts_list") {
        st->accounts.clear();
        int pending = 0;
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            AccountItem a;
            a.id = json_get_int(obj, "id");
            a.name = json_get_string(obj, "name");
            a.email = json_get_string(obj, "email");
            a.role = json_get_string(obj, "role");
            a.role_label = json_get_string(obj, "role_label");
            if (a.role_label.empty()) a.role_label = a.role.empty() ? "Не назначена" : a.role;
            a.account_status = json_get_string(obj, "account_status", "approved");
            a.requested_role = json_get_string(obj, "requested_role");
            a.requested_role_label = json_get_string(obj, "requested_role_label");
            a.requested_permissions = json_get_string_array(obj, "requested_permissions");
            a.linked_person_name = json_get_string(obj, "linked_person_name");
            a.department = json_get_string(obj, "department");
            if (a.account_status == "pending") ++pending;
            st->accounts.push_back(std::move(a));
        }
        st->pending_accounts = pending;
    } else if (ev == "cameras_list") {
        st->cameras.clear();
        std::unordered_map<int, bool> known_ids;
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            CameraItem c;
            c.id = json_get_int(obj, "id");
            c.name = json_get_string(obj, "name");
            c.zone = json_get_string(obj, "zone", "Главный вход");
            c.source = json_get_string(obj, "source", "0");
            c.active = json_get_bool(obj, "active", true);
            c.running = json_get_bool(obj, "running", false);
            c.connecting = json_get_bool(obj, "connecting", false);
            c.threshold_pct = json_get_int(obj, "threshold_pct", 68);
            c.fps = json_get_int(obj, "fps", 10);
            c.resolution = json_get_string(obj, "resolution", "1280x720");
            known_ids[c.id] = true;
            if (c.running) st->running_camera_ids[c.id] = true;
            else st->running_camera_ids.erase(c.id);
            st->cameras.push_back(std::move(c));
        }
        for (auto it = st->live_camera_frames.begin(); it != st->live_camera_frames.end();) {
            if (known_ids.find(it->first) == known_ids.end()) it = st->live_camera_frames.erase(it);
            else ++it;
        }
        st->camera_running = !st->running_camera_ids.empty();
    } else if (ev == "audit_list") {
        st->audit.clear();
        for (const auto& obj : json_get_object_array(json_line, "items")) {
            AuditItem a;
            a.id = json_get_int(obj, "id");
            a.actor = json_get_string(obj, "actor", "admin");
            a.action = json_get_string(obj, "action");
            a.created_at = json_get_string(obj, "created_at");
            a.badge_type = json_get_string(obj, "badge_type", "info");
            st->audit.push_back(std::move(a));
        }
    } else if (ev == "vault_status") {
        const std::string data = json_get_object(json_line, "data");
        if (!data.empty()) {
            st->vault.db_backend = json_get_string(data, "DB_BACKEND", st->db_backend);
            st->vault.database_url_masked = json_get_string(data, "DATABASE_URL");
            st->vault.ydb_endpoint = json_get_string(data, "YDB_ENDPOINT", "grpcs://ydb.serverless.yandexcloud.net:2135");
            st->vault.ydb_database = json_get_string(data, "YDB_DATABASE", "/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub");
            st->vault.ydb_sa_key_file = json_get_string(data, "ydb_sa_key_file");
            st->vault.ydb_key_name = json_get_string(data, "ydb_key_name");
            st->vault.ydb_sa_id = json_get_string(data, "ydb_sa_id");
            st->vault.ydb_auth_configured = (json_get_string(data, "ydb_auth_configured") == "1");
            st->vault.web_access_mode = json_get_string(data, "web_access_mode", st->web_mode);
            st->vault.aes_masked = json_get_string(data, "FACECORE_AES_KEY");
            st->vault.hmac_masked = json_get_string(data, "FACECORE_HMAC_KEY");
            st->vault.aes_configured = (json_get_string(data, "aes_configured") == "1");
            st->vault.hmac_configured = (json_get_string(data, "hmac_configured") == "1");
            st->vault.env_path = json_get_string(data, "env_path");
        }
    } else if (ev == "backups_list") {
        st->backups_count = static_cast<int>(json_get_object_array(json_line, "items").size());
    } else if (ev == "journal_added") {
        st->today_visits = json_get_int(json_line, "today_visits", st->today_visits + 1);
        st->inside_count = json_get_int(json_line, "inside_count", st->inside_count);
        st->bridge->send_command("{\"cmd\":\"list_journal\"}");
    } else if (ev == "camera_started") {
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        st->running_camera_ids[camera_id] = true;
        for (auto& cam : st->cameras) if (cam.id == camera_id) { cam.running = true; cam.connecting = false; }
        st->camera_running = !st->running_camera_ids.empty();
        if (st->running_camera_ids.size() == 1) {
            show_toast(st, json_get_string(json_line, "camera_label", "Камера") + " подключена", "success");
        }
    } else if (ev == "camera_reconnecting") {
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        for (auto& cam : st->cameras) if (cam.id == camera_id) { cam.running = false; cam.connecting = true; }
        st->live_camera_frames.erase(camera_id);
        st->running_camera_ids.erase(camera_id);
        st->camera_running = !st->running_camera_ids.empty();
    } else if (ev == "camera_reconnected") {
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        st->running_camera_ids[camera_id] = true;
        for (auto& cam : st->cameras) if (cam.id == camera_id) { cam.running = true; cam.connecting = false; }
        st->camera_running = !st->running_camera_ids.empty();
    } else if (ev == "camera_worker_stopped") {
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        st->running_camera_ids.erase(camera_id);
        st->live_camera_frames.erase(camera_id);
        for (auto& cam : st->cameras) if (cam.id == camera_id) { cam.running = false; cam.connecting = false; }
        st->camera_running = !st->running_camera_ids.empty();
    } else if (ev == "camera_stopped") {
        st->camera_running = false;
        st->running_camera_ids.clear();
        for (auto& cam : st->cameras) { cam.running = false; cam.connecting = false; }
        st->live_camera_frames.clear();
        st->live_bmp.clear();
    } else if (ev == "camera_error") {
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        st->running_camera_ids.erase(camera_id);
        for (auto& cam : st->cameras) if (cam.id == camera_id) cam.running = false;
        st->camera_running = !st->running_camera_ids.empty();
        show_toast(st, json_get_string(json_line, "message", "Ошибка камеры"), "error");
    } else if (ev == "frame") {
        st->live_faces = json_get_int(json_line, "faces");
        st->live_latency_ms = json_get_int(json_line, "latency_ms");
        st->live_confidence = json_get_int(json_line, "confidence_pct");
        st->live_matched_name = json_get_string(json_line, "matched_name");
        const int camera_id = json_get_int(json_line, "camera_id", 0);
        const std::string path = json_get_string(json_line, "path");
        if (!path.empty()) {
            std::ifstream in(std::filesystem::path(utf8_to_wide(path)), std::ios::binary);
            if (in.is_open()) {
                std::vector<uint8_t> bytes;
                for (std::istreambuf_iterator<char> it(in), end; it != end; ++it) {
                    bytes.push_back(static_cast<uint8_t>(*it));
                }
                if (!bytes.empty()) {
                    st->live_camera_frames[camera_id] = bytes;
                    st->live_bmp = std::move(bytes);
                }
            }
        }
    } else if (ev == "toast") {
        show_toast(st, json_get_string(json_line, "message"), json_get_string(json_line, "kind", "info"));
    } else if (ev == "install_started") {
        st->installing_deps = true;
        show_toast(st, "Установка OpenCV/NumPy/Pillow/Flask/Psutil...", "info");
    } else if (ev == "install_done") {
        st->installing_deps = false;
        const bool ok = json_get_bool(json_line, "ok", false);
        show_toast(st, ok ? "Пакеты установлены! Нажмите «Рестарт»." : "Ошибка pip — смотрите журнал.", ok ? "success" : "error");
    }
}

void start_python_worker(AppState* st) {
    st->worker_ready = false;
    st->camera_running = false;
    push_log(st, "[C++] Запуск встроенного Python ML-воркера...");
    const bool ok = st->bridge->start_worker([st](const std::string& line) {
        if (!st->hwnd) return;
        auto* copy = new std::string(line);
        if (!PostMessageW(st->hwnd, WM_APP_WORKER_EVENT, 0, reinterpret_cast<LPARAM>(copy))) {
            delete copy;
        }
    });
    if (!ok) {
        show_toast(st, st->bridge->last_error(), "error");
    }
}

void handle_click_action(AppState* st, const std::string& action, int payload) {
    if (action == "win_min") {
        ShowWindow(st->hwnd, SW_MINIMIZE);
    } else if (action == "win_max") {
        ShowWindow(st->hwnd, IsZoomed(st->hwnd) ? SW_RESTORE : SW_MAXIMIZE);
    } else if (action == "win_close") {
        DestroyWindow(st->hwnd);
    } else if (action == "nav_page") {
        st->page = static_cast<PageId>(std::clamp(payload, 0, 5));
        if (st->page == PageId::People) st->bridge->send_command("{\"cmd\":\"list_people\"}");
        if (st->page == PageId::Journal) {
            st->bridge->send_command("{\"cmd\":\"list_journal\"}");
            st->bridge->send_command("{\"cmd\":\"list_audit\"}");
        }
        if (st->page == PageId::Accounts) {
            st->bridge->send_command("{\"cmd\":\"list_accounts\"}");
            st->bridge->send_command("{\"cmd\":\"list_roles\"}");
        }
        if (st->page == PageId::Cameras) st->bridge->send_command("{\"cmd\":\"list_cameras\"}");
        if (st->page == PageId::System) {
            st->bridge->send_command("{\"cmd\":\"get_health\"}");
            st->bridge->send_command("{\"cmd\":\"get_vault\"}");
        }
    } else if (action == "web_toggle") {
        st->bridge->send_command("{\"cmd\":\"web_toggle\"}");
    } else if (action == "toggle_theme") {
        st->cfg.theme = toggle_theme_mode(st->cfg.theme);
        st->pal = get_theme_palette(st->cfg.theme);
        save_app_config(st->ini_path, st->cfg);
        apply_window_dwm_style(st->hwnd, st->pal.use_dark_titlebar);
        show_toast(st, st->cfg.theme == ThemeMode::Dark ? "Включена тёмная тема" : "Включена светлая тема", "info");
    } else if (action == "refresh_all") {
        st->bridge->send_command("{\"cmd\":\"status\"}");
        st->bridge->send_command("{\"cmd\":\"list_people\"}");
        st->bridge->send_command("{\"cmd\":\"list_journal\"}");
        st->bridge->send_command("{\"cmd\":\"list_accounts\"}");
        st->bridge->send_command("{\"cmd\":\"list_cameras\"}");
        st->bridge->send_command("{\"cmd\":\"list_audit\"}");
        show_toast(st, "Данные Control Plane обновлены", "info");
    } else if (action == "refresh_accounts") {
        st->bridge->send_command("{\"cmd\":\"list_accounts\"}");
        st->bridge->send_command("{\"cmd\":\"list_roles\"}");
    } else if (action == "create_role") {
        FormDialogData d;
        d.title = L"Создать или изменить роль";
        d.subtitle = L"Новый код создаёт роль, существующий код обновляет её. Права: dashboard:read, dashboard:self, schedule:read/write, analytics:read, reports:read/generate, attendance:read_all, attendance:read_self, attendance:export, attendance:checkout, people:read, camera:view, camera:recognize, notifications:read, profile:self .";
        d.label1 = L"Системный код роли:";
        d.label2 = L"Отображаемое название:";
        d.label3 = L"Права (через запятую):";
        d.val1 = L"new_role";
        d.val2 = L"Новая роль";
        d.val3 = L"profile:self";
        d.ok_text = L"Сохранить роль";
        d.dpi_scale = st->dpi_scale; d.pal = st->pal;
        if (prompt_form_dialog(st->hwnd, d)) {
            const std::string name = wide_to_utf8(d.val1);
            const std::string label = wide_to_utf8(d.val2);
            const std::string raw = wide_to_utf8(d.val3);
            std::vector<std::string> perms, pages;
            std::string token;
            for (char ch : raw + ",") {
                if (ch == ',') {
                    const auto first = token.find_first_not_of(" \t");
                    const auto last = token.find_last_not_of(" \t");
                    if (first != std::string::npos) {
                        const std::string p = token.substr(first, last - first + 1);
                        perms.push_back(p);
                        const auto sep = p.find(':');
                        if (sep != std::string::npos) {
                            const std::string section = p.substr(0, sep);
                            if (section == "dashboard" || section == "camera" || section == "attendance" ||
                                section == "people" || section == "schedule" || section == "analytics" ||
                                section == "reports" || section == "notifications" || section == "profile") {
                                if (std::find(pages.begin(), pages.end(), section) == pages.end()) pages.push_back(section);
                            }
                        }
                    }
                    token.clear();
                } else token.push_back(ch);
            }
            std::string perm_json = "[", page_json = "[";
            for (size_t i = 0; i < perms.size(); ++i) { if (i) perm_json += ","; perm_json += "\"" + json_escape(perms[i]) + "\""; }
            for (size_t i = 0; i < pages.size(); ++i) { if (i) page_json += ","; page_json += "\"" + json_escape(pages[i]) + "\""; }
            perm_json += "]"; page_json += "]";
            const bool self_scoped = std::find(perms.begin(), perms.end(), "attendance:read_self") != perms.end() &&
                                     std::find(perms.begin(), perms.end(), "attendance:read_all") == perms.end();
            st->bridge->send_command("{\"cmd\":\"upsert_role\",\"name\":\"" + json_escape(name) +
                "\",\"label\":\"" + json_escape(label) + "\",\"description\":\"Настраиваемая роль\""
                ",\"permissions\":" + perm_json + ",\"pages\":" + page_json +
                ",\"self_scoped\":" + (self_scoped ? "true" : "false") + "}");
        }
    } else if (action == "delete_role_prompt") {
        FormDialogData d;
        d.title = L"Удалить роль";
        d.subtitle = L"Удалить можно только роль, не назначенную пользователям.";
        d.label1 = L"Код роли:";
        d.label2 = L"Подтверждение (введите DELETE):";
        d.val2 = L"";
        d.label3 = L"";
        d.ok_text = L"Удалить";
        d.dpi_scale = st->dpi_scale; d.pal = st->pal;
        if (prompt_form_dialog(st->hwnd, d) && wide_to_utf8(d.val2) == "DELETE")
            st->bridge->send_command("{\"cmd\":\"delete_role\",\"name\":\"" + json_escape(wide_to_utf8(d.val1)) + "\"}");
    } else if (action == "assign_role") {
        FormDialogData d;
        d.title = L"Назначить динамическую роль";
        d.subtitle = utf8_to_wide("Доступные роли: " + st->roles_summary + ". Введите код нужной роли.");
        d.label1 = L"Код роли:";
        d.label2 = L"";
        d.val1 = L"";
        d.val2 = L"";
        d.label3 = L"";
        d.ok_text = L"Назначить";
        d.dpi_scale = st->dpi_scale; d.pal = st->pal;
        if (prompt_form_dialog(st->hwnd, d))
            st->bridge->send_command("{\"cmd\":\"approve_account\",\"id\":" + std::to_string(payload) +
                ",\"role\":\"" + json_escape(wide_to_utf8(d.val1)) + "\"}");
    } else if (action == "decline_account") {
        st->bridge->send_command("{\"cmd\":\"decline_account\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "block_account") {
        st->bridge->send_command("{\"cmd\":\"block_account\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "delete_account") {
        st->bridge->send_command("{\"cmd\":\"delete_account\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "add_camera") {
        FormDialogData d;
        d.title = L"Добавить камеру (Control Plane)";
        d.subtitle = L"Регистрация новой камеры и зоны контроля доступа";
        d.label1 = L"Название камеры:";
        d.label2 = L"Зона / Помещение:";
        d.label3 = L"Источник (0, 1 или rtsp://...):";
        d.val2 = L"Главный вход";
        d.val3 = std::to_wstring(st->cameras.size());
        d.ok_text = L"Добавить";
        d.dpi_scale = st->dpi_scale;
        d.pal = st->pal;
        if (prompt_form_dialog(st->hwnd, d)) {
            st->bridge->send_command(
                "{\"cmd\":\"add_camera\",\"name\":\"" + json_escape(wide_to_utf8(d.val1)) +
                "\",\"zone\":\"" + json_escape(wide_to_utf8(d.val2)) +
                "\",\"source\":\"" + json_escape(wide_to_utf8(d.val3.empty() ? L"0" : d.val3)) + "\"}");
        }
    } else if (action == "camera_settings") {
        for (const auto& cam : st->cameras) {
            if (cam.id != payload) continue;
            FormDialogData d;
            d.title = L"Индивидуальные настройки камеры";
            d.subtitle = utf8_to_wide(cam.name + " · " + cam.zone);
            d.label1 = L"Порог совпадения (45–96):";
            d.label2 = L"Частота кадров (1–15 FPS):";
            d.label3 = L"Разрешение (1280x720 / 960x540 / 640x360):";
            d.val1 = std::to_wstring(cam.threshold_pct);
            d.val2 = std::to_wstring(cam.fps);
            d.val3 = utf8_to_wide(cam.resolution);
            d.ok_text = L"Сохранить";
            d.dpi_scale = st->dpi_scale;
            d.pal = st->pal;
            if (prompt_form_dialog(st->hwnd, d)) {
                try {
                    const int threshold = std::clamp(std::stoi(d.val1), 45, 96);
                    const int fps = std::clamp(std::stoi(d.val2), 1, 15);
                    const std::string resolution = wide_to_utf8(d.val3);
                    st->bridge->send_command(
                        "{\"cmd\":\"update_camera_settings\",\"id\":" + std::to_string(cam.id) +
                        ",\"threshold_pct\":" + std::to_string(threshold) +
                        ",\"fps\":" + std::to_string(fps) +
                        ",\"resolution\":\"" + json_escape(resolution) + "\"}");
                } catch (...) {
                    show_toast(st, "Некорректные настройки камеры", "error");
                }
            }
            break;
        }
    } else if (action == "connect_camera") {
        st->bridge->send_command("{\"cmd\":\"connect_camera\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "disconnect_camera") {
        st->bridge->send_command("{\"cmd\":\"disconnect_camera\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "delete_camera") {
        st->bridge->send_command("{\"cmd\":\"delete_camera\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "select_camera_item") {
        for (const auto& cam : st->cameras) {
            if (cam.id == payload) {
                try {
                    st->cfg.camera_index = std::max(0, std::stoi(cam.source));
                    save_app_config(st->ini_path, st->cfg);
                    show_toast(st, "Выбрана камера: " + cam.name, "success");
                } catch (...) {
                    show_toast(st, "RTSP камера выбрана: " + cam.name, "info");
                }
                break;
            }
        }
    } else if (action == "set_web_lan") {
        st->bridge->send_command("{\"cmd\":\"set_web_mode\",\"mode\":\"lan\"}");
    } else if (action == "set_web_public") {
        st->bridge->send_command("{\"cmd\":\"set_web_mode\",\"mode\":\"public\"}");
    } else if (action == "open_wifi_firewall") {
        const int safe_port = std::clamp(st->web_port, 1, 65535);
        const std::wstring args =
            L"advfirewall firewall add rule name=\"Cerberus Web Portal TCP " + std::to_wstring(safe_port) +
            L"\" dir=in action=allow protocol=TCP localport=" + std::to_wstring(safe_port) + L" profile=any";
        HINSTANCE res = ShellExecuteW(st->hwnd, L"runas", L"netsh.exe", args.c_str(), nullptr, SW_HIDE);
        if (reinterpret_cast<intptr_t>(res) > 32) {
            st->web_firewall_open = true;
            push_log(st, "[Wi-Fi] Открыт входящий TCP-порт " + std::to_string(safe_port) + " в Брандмауэре Windows.");
            show_toast(st, "Порт Wi-Fi " + std::to_string(safe_port) + " открыт! Сайт доступен по " + st->web_network_url, "success");
            st->bridge->send_command("{\"cmd\":\"status\"}");
        } else {
            show_toast(st, "Отменено открытие порта в Брандмауэре Windows", "warning");
        }
    } else if (action == "backup_db") {
        st->bridge->send_command("{\"cmd\":\"backup_db\"}");
    } else if (action == "set_db_ydb") {
        st->bridge->send_command("{\"cmd\":\"save_db_config\",\"provider\":\"yandex_ydb\"}");
    } else if (action == "set_db_pg") {
        st->bridge->send_command("{\"cmd\":\"save_db_config\",\"provider\":\"postgresql\"}");
    } else if (action == "set_db_sqlite") {
        st->bridge->send_command("{\"cmd\":\"save_db_config\",\"provider\":\"sqlite\"}");
    } else if (action == "config_cloud_db") {
        FormDialogData d;
        d.dpi_scale = st->dpi_scale;
        d.pal = st->pal;
        if (st->db_backend == "postgresql") {
            d.title = L"Подключение PostgreSQL";
            d.subtitle = L"Строка подключения DATABASE_URL (хранится локально в .env)";
            d.label1 = L"DATABASE_URL (postgresql://user:pass@host:5432/db):";
            d.label2 = L"Режим:";
            d.val2 = L"postgresql";
            d.ok_text = L"Сохранить";
            if (prompt_form_dialog(st->hwnd, d)) {
                st->bridge->send_command(
                    "{\"cmd\":\"save_db_config\",\"DB_BACKEND\":\"postgresql\",\"DATABASE_URL\":\"" +
                    json_escape(wide_to_utf8(d.val1)) + "\"}");
            }
        } else {
            d.title = L"Yandex Cloud YDB · sql-base-face-id";
            d.subtitle = L"Постоянный ключ сервисного аккаунта key.json (без обновления каждые 12ч)";
            d.label1 = L"Эндпоинт YDB (YDB_ENDPOINT):";
            d.label2 = L"Путь к базе данных (YDB_DATABASE):";
            d.label3 = L"Файл ключа сервисного аккаунта (key.json — автообновление токена):";
            d.val1 = st->vault.ydb_endpoint.empty() ? L"grpcs://ydb.serverless.yandexcloud.net:2135" : utf8_to_wide(st->vault.ydb_endpoint);
            d.val2 = st->vault.ydb_database.empty() ? L"/ru-central1/b1gsi8ph6dfbv04cq0a0/etnfi15v3alc5ai2m3ub" : utf8_to_wide(st->vault.ydb_database);
            d.val3 = utf8_to_wide(st->vault.ydb_sa_key_file);
            d.field3_file_picker = true;
            d.browse_text = L"Выбрать JSON...";
            d.ok_text = L"Сохранить";
            if (prompt_form_dialog(st->hwnd, d)) {
                const std::string key_or_tok = wide_to_utf8(d.val3);
                const bool is_json_path = key_or_tok.size() > 5 &&
                                          (key_or_tok.substr(key_or_tok.size() - 5) == ".json" ||
                                           key_or_tok.substr(key_or_tok.size() - 5) == ".JSON" ||
                                           key_or_tok.find('\\') != std::string::npos ||
                                           key_or_tok.find('/') != std::string::npos);
                std::string extra;
                if (!key_or_tok.empty()) {
                    extra = is_json_path
                                ? (",\"YDB_SA_KEY_FILE\":\"" + json_escape(key_or_tok) + "\"")
                                : (",\"YDB_ACCESS_TOKEN\":\"" + json_escape(key_or_tok) + "\"");
                }
                st->bridge->send_command(
                    "{\"cmd\":\"save_db_config\",\"DB_BACKEND\":\"yandex_ydb\",\"YDB_ENDPOINT\":\"" +
                    json_escape(wide_to_utf8(d.val1)) + "\",\"YDB_DATABASE\":\"" +
                    json_escape(wide_to_utf8(d.val2)) + "\"" + extra + "}");
            }
        }
    } else if (action == "test_db") {
        st->bridge->send_command("{\"cmd\":\"test_db\"}");
    } else if (action == "sync_cloud_db") {
        st->bridge->send_command("{\"cmd\":\"sync_cloud_db\"}");
    } else if (action == "rotate_aes_key") {
        st->bridge->send_command("{\"cmd\":\"rotate_aes_key\"}");
    } else if (action == "rotate_hmac_key") {
        st->bridge->send_command("{\"cmd\":\"rotate_hmac_key\"}");
    } else if (action == "start_camera") {
        if (!st->worker_ready) {
            show_toast(st, "Python ML не запущен — проверьте раздел «Система».", "error");
        } else {
            st->bridge->send_command("{\"cmd\":\"start_camera\",\"camera_index\":" + std::to_string(st->cfg.camera_index) +
                                     ",\"threshold_pct\":" + std::to_string(st->cfg.threshold_pct) + "}");
        }
    } else if (action == "stop_camera") {
        st->bridge->send_command("{\"cmd\":\"stop_camera\"}");
    } else if (action == "snap_recognize") {
        st->bridge->send_command("{\"cmd\":\"snap_recognize\"}");
    } else if (action == "add_person_camera") {
        std::string name, group;
        if (prompt_person_details(st->hwnd, st->pal, st->dpi_scale, L"Добавить человека (снимок с камеры)", name, group)) {
            st->bridge->send_command("{\"cmd\":\"add_person\",\"name\":\"" + json_escape(name) + "\",\"group\":\"" +
                                     json_escape(group) + "\",\"from_camera\":true,\"camera_index\":" +
                                     std::to_string(st->cfg.camera_index) + "}");
        }
    } else if (action == "add_person_file") {
        const std::string photo = pick_image_file(st->hwnd);
        if (!photo.empty()) {
            std::string name, group;
            if (prompt_person_details(st->hwnd, st->pal, st->dpi_scale, L"Добавить человека по фото", name, group)) {
                st->bridge->send_command("{\"cmd\":\"add_person\",\"name\":\"" + json_escape(name) + "\",\"group\":\"" +
                                         json_escape(group) + "\",\"from_camera\":false,\"photo_path\":\"" +
                                         json_escape(photo) + "\"}");
            }
        }
    } else if (action == "select_person") {
        st->selected_person_id = payload;
    } else if (action == "toggle_person") {
        st->bridge->send_command("{\"cmd\":\"toggle_person\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "delete_person") {
        st->bridge->send_command("{\"cmd\":\"delete_person\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "select_journal") {
        st->selected_journal_id = payload;
    } else if (action == "filter_journal") {
        st->journal_filter = payload;
        st->scroll_journal = 0;
        if (payload == 4) st->bridge->send_command("{\"cmd\":\"list_audit\"}");
    } else if (action == "delete_journal_item") {
        st->bridge->send_command("{\"cmd\":\"delete_journal_item\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "delete_audit_item") {
        st->bridge->send_command("{\"cmd\":\"delete_audit_item\",\"id\":" + std::to_string(payload) + "}");
    } else if (action == "clear_journal") {
        const std::string scope =
            (payload == 1) ? "entered"
            : (payload == 2) ? "exited"
            : (payload == 3) ? "unknown"
            : (payload == 4) ? "audit"
                             : "all";
        st->bridge->send_command("{\"cmd\":\"clear_journal\",\"scope\":\"" + scope + "\"}");
    } else if (action == "export_csv") {
        st->bridge->send_command("{\"cmd\":\"export_csv\"}");
    } else if (action == "cam_dec") {
        st->cfg.camera_index = std::max(0, st->cfg.camera_index - 1);
        save_app_config(st->ini_path, st->cfg);
    } else if (action == "cam_inc") {
        st->cfg.camera_index = std::min(64, st->cfg.camera_index + 1);
        save_app_config(st->ini_path, st->cfg);
    } else if (action == "thr_dec") {
        st->cfg.threshold_pct = std::max(45, st->cfg.threshold_pct - 2);
        save_app_config(st->ini_path, st->cfg);
        st->bridge->send_command("{\"cmd\":\"set_threshold\",\"threshold_pct\":" + std::to_string(st->cfg.threshold_pct) + "}");
    } else if (action == "thr_inc") {
        st->cfg.threshold_pct = std::min(96, st->cfg.threshold_pct + 2);
        save_app_config(st->ini_path, st->cfg);
        st->bridge->send_command("{\"cmd\":\"set_threshold\",\"threshold_pct\":" + std::to_string(st->cfg.threshold_pct) + "}");
    } else if (action == "restart_worker") {
        start_python_worker(st);
    } else if (action == "install_deps") {
        if (!st->installing_deps) {
            st->bridge->send_command("{\"cmd\":\"install_deps\"}");
        }
    }
    InvalidateRect(st->hwnd, nullptr, FALSE);
}

LRESULT CALLBACK main_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    auto* st = reinterpret_cast<AppState*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));

    switch (msg) {
        case WM_CREATE: {
            auto* cs = reinterpret_cast<CREATESTRUCTW*>(lParam);
            st = static_cast<AppState*>(cs->lpCreateParams);
            st->hwnd = hwnd;
            st->dpi = query_window_dpi(hwnd);
            st->dpi_scale = compute_dpi_scale(st->dpi);
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(st));
            st->pal = get_theme_palette(st->cfg.theme);
            apply_window_dwm_style(hwnd, st->pal.use_dark_titlebar);
            SetTimer(hwnd, TIMER_HEALTH_ID, 5000, nullptr);
            start_python_worker(st);
            return 0;
        }

        case WM_DPICHANGED: {
            if (st) {
                const UINT new_dpi = HIWORD(wParam);
                st->dpi = (new_dpi >= 72 && new_dpi <= 480) ? new_dpi : query_window_dpi(hwnd);
                st->dpi_scale = compute_dpi_scale(st->dpi);
                if (const auto* suggested = reinterpret_cast<const RECT*>(lParam)) {
                    SetWindowPos(
                        hwnd,
                        nullptr,
                        suggested->left,
                        suggested->top,
                        suggested->right - suggested->left,
                        suggested->bottom - suggested->top,
                        SWP_NOZORDER | SWP_NOACTIVATE);
                }
                InvalidateRect(hwnd, nullptr, FALSE);
            }
            return 0;
        }

        case WM_NCCALCSIZE: {
            if (wParam == TRUE) return 0;  // Убираем стандартную рамку — рисуем свой гладкий titlebar
            break;
        }

        case WM_GETMINMAXINFO: {
            auto* mmi = reinterpret_cast<MINMAXINFO*>(lParam);
            const float s = st ? st->dpi_scale : 1.0f;
            mmi->ptMinTrackSize.x = scale_dip_px(940.0f, s);
            mmi->ptMinTrackSize.y = scale_dip_px(620.0f, s);
            return 0;
        }

        case WM_NCHITTEST: {
            POINT pt{GET_X_LPARAM(lParam), GET_Y_LPARAM(lParam)};
            ScreenToClient(hwnd, &pt);
            RECT rc{};
            GetClientRect(hwnd, &rc);
            const float s = st ? st->dpi_scale : 1.0f;
            const int b = std::max(6, scale_dip_px(6.0f, s));
            const bool left = pt.x < b;
            const bool right = pt.x >= rc.right - b;
            const bool top = pt.y < b;
            const bool bottom = pt.y >= rc.bottom - b;
            if (top && left) return HTTOPLEFT;
            if (top && right) return HTTOPRIGHT;
            if (bottom && left) return HTBOTTOMLEFT;
            if (bottom && right) return HTBOTTOMRIGHT;
            if (left) return HTLEFT;
            if (right) return HTRIGHT;
            if (top) return HTTOP;
            if (bottom) return HTBOTTOM;
            if (pt.y < scale_dip_px(44.0f, s) && pt.x < rc.right - scale_dip_px(138.0f, s)) return HTCAPTION;
            return HTCLIENT;
        }

        case WM_ERASEBKGND:
            return 1;  // Двойная буферизация в WM_PAINT — полностью убирает мерцание!

        case WM_PAINT: {
            PAINTSTRUCT ps{};
            HDC hdc = BeginPaint(hwnd, &ps);
            RECT rc{};
            GetClientRect(hwnd, &rc);
            if (rc.right > 0 && rc.bottom > 0 && st) {
                render_frame(st, hdc, rc.right, rc.bottom);
            }
            EndPaint(hwnd, &ps);
            return 0;
        }

        case WM_MOUSEMOVE: {
            if (!st) break;
            if (!st->tracking_mouse) {
                TRACKMOUSEEVENT tme{sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0};
                TrackMouseEvent(&tme);
                st->tracking_mouse = true;
            }
            const float mx = unscale_px_dip(GET_X_LPARAM(lParam), st->dpi_scale);
            const float my = unscale_px_dip(GET_Y_LPARAM(lParam), st->dpi_scale);
            std::string found_act;
            int found_pay = 0;
            // Идём с конца (кнопки внутри строк лежат поверх самой строки)
            for (auto it = st->hits.rbegin(); it != st->hits.rend(); ++it) {
                if (it->rect.Contains(mx, my)) {
                    found_act = it->action;
                    found_pay = it->payload;
                    break;
                }
            }
            if (found_act != st->hovered_action || found_pay != st->hovered_payload) {
                st->hovered_action = found_act;
                st->hovered_payload = found_pay;
                SetCursor(LoadCursorW(nullptr, found_act.empty() ? IDC_ARROW : IDC_HAND));
                InvalidateRect(hwnd, nullptr, FALSE);
            }
            return 0;
        }

        case WM_SETCURSOR: {
            if (st && LOWORD(lParam) == HTCLIENT) {
                SetCursor(LoadCursorW(nullptr, st->hovered_action.empty() ? IDC_ARROW : IDC_HAND));
                return TRUE;
            }
            break;
        }

        case WM_MOUSELEAVE: {
            if (st) {
                st->tracking_mouse = false;
                st->hovered_action.clear();
                st->hovered_payload = 0;
                InvalidateRect(hwnd, nullptr, FALSE);
            }
            return 0;
        }

        case WM_LBUTTONUP: {
            if (!st) break;
            const float mx = unscale_px_dip(GET_X_LPARAM(lParam), st->dpi_scale);
            const float my = unscale_px_dip(GET_Y_LPARAM(lParam), st->dpi_scale);
            for (auto it = st->hits.rbegin(); it != st->hits.rend(); ++it) {
                if (it->rect.Contains(mx, my)) {
                    handle_click_action(st, it->action, it->payload);
                    break;
                }
            }
            return 0;
        }

        case WM_MOUSEWHEEL: {
            if (!st) break;
            const int delta = GET_WHEEL_DELTA_WPARAM(wParam);
            const int step = (delta > 0) ? -48 : 48;
            if (st->page == PageId::Home) st->scroll_camera_grid = std::max(0, st->scroll_camera_grid + step);
            if (st->page == PageId::People) st->scroll_people = std::max(0, st->scroll_people + step);
            if (st->page == PageId::Journal) st->scroll_journal = std::max(0, st->scroll_journal + step);
            if (st->page == PageId::Accounts) st->scroll_accounts = std::max(0, st->scroll_accounts + step);
            if (st->page == PageId::Cameras) st->scroll_cameras = std::max(0, st->scroll_cameras + step);
            InvalidateRect(hwnd, nullptr, FALSE);
            return 0;
        }

        case WM_TIMER: {
            if (wParam == TIMER_TOAST_ID && st) {
                st->toast_visible = false;
                KillTimer(hwnd, TIMER_TOAST_ID);
                InvalidateRect(hwnd, nullptr, FALSE);
            } else if (wParam == TIMER_HEALTH_ID && st && st->worker_ready && st->bridge) {
                st->bridge->send_command("{\"cmd\":\"get_health\"}");
            }
            return 0;
        }

        case WM_APP_WORKER_EVENT: {
            std::unique_ptr<std::string> line(reinterpret_cast<std::string*>(lParam));
            if (st && line) {
                handle_worker_json(st, *line);
                InvalidateRect(hwnd, nullptr, FALSE);
            }
            return 0;
        }

        case WM_SIZE:
            InvalidateRect(hwnd, nullptr, FALSE);
            return 0;

        case WM_DESTROY: {
            if (st) {
                if (st->bridge) {
                    st->bridge->stop_worker();
                }
                st->thumb_cache.clear();
            }
            PostQuitMessage(0);
            return 0;
        }
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

}  // namespace

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE, PWSTR, int nCmdShow) {
    // Включаем нативную поддержку высокого DPI (2K 150%, 4K 200%) ДО создания окон и GDI+!
    enable_high_dpi_awareness();

    Gdiplus::GdiplusStartupInput gp_in;
    ULONG_PTR gp_token = 0;
    Gdiplus::GdiplusStartup(&gp_token, &gp_in, nullptr);

    wchar_t exe_buf[MAX_PATH]{};
    GetModuleFileNameW(nullptr, exe_buf, MAX_PATH);
    const std::filesystem::path exe_dir = std::filesystem::path(exe_buf).parent_path();

    AppState state;
    state.dpi = query_window_dpi(nullptr);
    state.dpi_scale = compute_dpi_scale(state.dpi);
    state.project_root = cerberus::find_project_root(exe_dir);
    state.ini_path = state.project_root / "cerberus_app.ini";
    state.cfg = cerberus::load_app_config(state.ini_path);
    state.bridge = std::make_unique<cerberus::PythonBridge>(state.project_root);

    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.style = CS_HREDRAW | CS_VREDRAW | CS_DBLCLKS;
    wc.lpfnWndProc = main_wnd_proc;
    wc.hInstance = hInstance;
    wc.hIcon = LoadIconW(hInstance, MAKEINTRESOURCEW(101));
    wc.hIconSm = LoadIconW(hInstance, MAKEINTRESOURCEW(101));
    wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    wc.lpszClassName = L"CerberusModernDesktopWindow";
    RegisterClassExW(&wc);

    RECT wa{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
    SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0);
    const int wa_w = std::max(800, static_cast<int>(wa.right - wa.left));
    const int wa_h = std::max(600, static_cast<int>(wa.bottom - wa.top));

    const int win_w = std::min(scale_dip_px(1120.0f, state.dpi_scale), wa_w - 40);
    const int win_h = std::min(scale_dip_px(700.0f, state.dpi_scale), wa_h - 40);
    const int sx = wa.left + (wa_w - win_w) / 2;
    const int sy = wa.top + (wa_h - win_h) / 2;

    HWND hwnd = CreateWindowExW(
        0,
        wc.lpszClassName,
        L"Cerberus Control Plane v5.0",
        WS_POPUP | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU,
        sx,
        sy,
        win_w,
        win_h,
        nullptr,
        nullptr,
        hInstance,
        &state);

    if (!hwnd) {
        Gdiplus::GdiplusShutdown(gp_token);
        return 1;
    }

    ShowWindow(hwnd, nCmdShow);
    UpdateWindow(hwnd);

    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    state.thumb_cache.clear();
    Gdiplus::GdiplusShutdown(gp_token);
    return 0;
}

#else

// Кросс-платформенная сборка для Linux / macOS (консольный Control Plane клиент к ml_worker.py)
int main(int argc, char** argv) {
    using namespace cerberus;

    const auto root = find_project_root(std::filesystem::current_path());
    const auto ini_path = root / "cerberus_app.ini";
    AppConfig cfg = load_app_config(ini_path);

    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--theme" && i + 1 < argc) {
            cfg.theme = parse_theme(argv[++i]);
            save_app_config(ini_path, cfg);
        }
    }

    PythonBridge bridge(root);
    std::cout << "[Cerberus Control Plane C++17 v5.0] Корень: " << root << " | Тема: " << theme_to_string(cfg.theme) << "\n";
    if (!bridge.start_worker([](const std::string& line) {
            const std::string ev = json_get_string(line, "event");
            if (ev == "log" || ev == "toast") {
                std::cout << "  " << json_get_string(line, "message") << "\n";
            } else if (ev == "status") {
                std::cout << "  [status] Python " << json_get_string(line, "python_version")
                          << " | OpenCV=" << (json_get_bool(line, "cv2_ok") ? "OK" : "NO")
                          << " | Web=" << (json_get_bool(line, "web_running") ? "ON" : "OFF")
                          << " | DB=" << json_get_string(line, "db_backend", "sqlite")
                          << " | CPU=" << json_get_double(line, "cpu_pct") << "%"
                          << " | RAM=" << json_get_double(line, "ram_pct") << "%"
                          << " | People=" << json_get_int(line, "people_count")
                          << " | Inside=" << json_get_int(line, "inside_count") << "\n";
            }
        })) {
        std::cerr << "[Ошибка] " << bridge.last_error() << "\n";
        return 1;
    }

    std::this_thread::sleep_for(std::chrono::milliseconds(500));
    bridge.stop_worker();
    return 0;
}

#endif
