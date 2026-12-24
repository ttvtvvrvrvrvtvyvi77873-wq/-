/**
 * Управление светлой и тёмной темой для нативного C++17 приложения (`cpp_app/src/theme.hpp`).
 * ============================================================================================
 *
 * Вдохновлено современным чистым десктоп-дизайном (тёмный графит + аккуратные карточки +
 * плавное синее/индиго выделение активной строки + цветные индикаторы статуса) с мгновенным
 * переключением на чистую светлую тему.
 */

#pragma once

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <string>

namespace faceaccess {

enum class ThemeMode {
    Light,
    Dark,
};

struct RgbColor {
    uint8_t r;
    uint8_t g;
    uint8_t b;
};

struct ThemePalette {
    ThemeMode mode;
    RgbColor window_bg;       // Основной фон рабочей области
    RgbColor titlebar_bg;     // Верхняя панель окна
    RgbColor sidebar_bg;      // Левая узкая панель с иконками
    RgbColor card_bg;         // Карточка / строка списка
    RgbColor card_hover;      // Подсветка карточки при наведении
    RgbColor card_selected;   // Фон выбранной строки
    RgbColor border;          // Тонкая граница карточки
    RgbColor border_active;   // Акцентная обводка выбранной строки
    RgbColor text_primary;    // Основной текст
    RgbColor text_muted;      // Вторичный текст / подписи
    RgbColor brand_badge;     // Лавандово-индиго значок FA вверху сайдбара
    RgbColor brand_text;      // Текст внутри значка FA
    RgbColor accent;          // Основная акцентная кнопка (синий)
    RgbColor accent_hover;    // Наведение на акцентную кнопку
    RgbColor accent_text;     // Текст на акцентной кнопке
    RgbColor tag_green;       // Тег ML / ACTIVE (как VLESS)
    RgbColor tag_blue;        // Тег протокола / модели (как REALITY)
    RgbColor tag_amber;       // Тег формата / предупреждения (как JSON)
    RgbColor success;         // Зелёная точка статуса
    RgbColor warning;         // Жёлтая точка статуса
    RgbColor danger;          // Красная точка / кнопка удаления
    RgbColor log_bg;          // Фон консоли логов в Настройках
    RgbColor log_text;        // Текст логов
    bool use_dark_titlebar;
};

inline std::string theme_to_string(ThemeMode mode) {
    return mode == ThemeMode::Dark ? "dark" : "light";
}

inline ThemeMode parse_theme(const std::string& raw) {
    std::string lower = raw;
    std::transform(lower.begin(), lower.end(), lower.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    if (lower == "dark" || lower == "1" || lower == "true") {
        return ThemeMode::Dark;
    }
    return ThemeMode::Light;
}

inline ThemeMode toggle_theme_mode(ThemeMode mode) {
    return mode == ThemeMode::Dark ? ThemeMode::Light : ThemeMode::Dark;
}

inline ThemePalette get_theme_palette(ThemeMode mode) {
    if (mode == ThemeMode::Dark) {
        return ThemePalette{
            ThemeMode::Dark,
            {17, 19, 24},     // window_bg      (#111318)
            {20, 22, 28},     // titlebar_bg    (#14161c)
            {26, 28, 35},     // sidebar_bg     (#1a1c23)
            {25, 28, 36},     // card_bg        (#191c24)
            {34, 38, 49},     // card_hover     (#222631)
            {28, 35, 52},     // card_selected  (#1c2334)
            {42, 47, 60},     // border         (#2a2f3c)
            {82, 132, 238},   // border_active  (#5284ee)
            {242, 245, 250},  // text_primary   (#f2f5fa)
            {138, 146, 166},  // text_muted     (#8a92a6)
            {156, 158, 254},  // brand_badge    (#9c9efe - как бейдж IN)
            {20, 22, 32},     // brand_text     (#141620)
            {72, 126, 240},   // accent         (#487ef0)
            {96, 146, 248},   // accent_hover   (#6092f8)
            {255, 255, 255},  // accent_text
            {116, 198, 92},   // tag_green      (#74c65c)
            {94, 156, 246},   // tag_blue       (#5e9cf6)
            {226, 178, 72},   // tag_amber      (#e2b248)
            {52, 211, 153},   // success        (#34d399)
            {245, 191, 66},   // warning        (#f5bf42)
            {239, 98, 98},    // danger         (#ef6262)
            {13, 15, 20},     // log_bg         (#0d0f14)
            {206, 214, 230},  // log_text       (#ced6e6)
            true,
        };
    }

    return ThemePalette{
        ThemeMode::Light,
        {244, 246, 251},  // window_bg      (#f4f6fb)
        {255, 255, 255},  // titlebar_bg    (#ffffff)
        {237, 241, 248},  // sidebar_bg     (#edf1f8)
        {255, 255, 255},  // card_bg        (#ffffff)
        {246, 248, 253},  // card_hover     (#f6f8fd)
        {238, 244, 255},  // card_selected  (#eef4ff)
        {218, 225, 237},  // border         (#dae1ed)
        {59, 113, 235},   // border_active  (#3b71eb)
        {19, 25, 39},     // text_primary   (#131927)
        {100, 112, 135},  // text_muted     (#647087)
        {94, 102, 242},   // brand_badge    (#5e66f2)
        {255, 255, 255},  // brand_text
        {37, 99, 235},    // accent         (#2563eb)
        {29, 78, 216},    // accent_hover   (#1d4ed8)
        {255, 255, 255},  // accent_text
        {22, 163, 74},    // tag_green      (#16a34a)
        {37, 99, 235},    // tag_blue       (#2563eb)
        {180, 118, 12},   // tag_amber      (#b4760c)
        {22, 163, 74},    // success        (#16a34a)
        {217, 119, 6},    // warning        (#d97706)
        {220, 38, 38},    // danger         (#dc2626)
        {241, 245, 251},  // log_bg         (#f1f5fb)
        {30, 41, 59},     // log_text       (#1e293b)
        false,
    };
}

inline std::string build_app_url(int port, const std::string& page, ThemeMode mode) {
    std::string clean_page = page;
    if (!clean_page.empty() && clean_page[0] == '/') {
        clean_page.erase(0, 1);
    }
    return "http://127.0.0.1:" + std::to_string(port) + "/" + clean_page + "?theme=" + theme_to_string(mode);
}

inline float compute_dpi_scale(unsigned int dpi) {
    if (dpi < 72u || dpi > 480u) {
        return 1.0f;
    }
    return static_cast<float>(dpi) / 96.0f;
}

inline int scale_dip_px(float logical_dip, float dpi_scale) {
    const float safe_scale = (dpi_scale >= 0.75f && dpi_scale <= 5.0f) ? dpi_scale : 1.0f;
    const float scaled = logical_dip * safe_scale;
    return static_cast<int>(scaled >= 0.0f ? (scaled + 0.5f) : (scaled - 0.5f));
}

inline float unscale_px_dip(int physical_px, float dpi_scale) {
    const float safe_scale = (dpi_scale >= 0.75f && dpi_scale <= 5.0f) ? dpi_scale : 1.0f;
    return static_cast<float>(physical_px) / safe_scale;
}

}  // namespace faceaccess
