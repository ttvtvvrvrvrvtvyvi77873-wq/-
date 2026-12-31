/**
 * Управление светлой и тёмной темой для нативного C++17 приложения (`cpp_app/src/theme.hpp`).
 * ============================================================================================
 *
 * Matrix-inspired control-room design: near-black green surfaces, restrained phosphor
 * highlights, readable telemetry and a separate light mode.
 */

#pragma once

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <string>

namespace cerberus {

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
    if (lower == "light" || lower == "0" || lower == "false") {
        return ThemeMode::Light;
    }
    return ThemeMode::Dark;
}

inline ThemeMode toggle_theme_mode(ThemeMode mode) {
    return mode == ThemeMode::Dark ? ThemeMode::Light : ThemeMode::Dark;
}

inline ThemePalette get_theme_palette(ThemeMode mode) {
    if (mode == ThemeMode::Dark) {
        return ThemePalette{
            ThemeMode::Dark,
            {2, 8, 5},       // window_bg      (#020805)
            {3, 15, 8},      // titlebar_bg    (#030f08)
            {2, 11, 7},      // sidebar_bg     (#020b07)
            {5, 19, 11},     // card_bg        (#05130b)
            {9, 33, 18},     // card_hover     (#092112)
            {8, 44, 22},     // card_selected  (#082c16)
            {23, 65, 41},    // border         (#174129)
            {0, 245, 130},   // border_active  (#00f582)
            {216, 255, 231}, // text_primary   (#d8ffe7)
            {126, 174, 144}, // text_muted     (#7eae90)
            {0, 75, 38},     // brand_badge    (#004b26)
            {180, 255, 211}, // brand_text     (#b4ffd3)
            {0, 145, 75},    // accent         (#00914b)
            {0, 190, 100},   // accent_hover   (#00be64)
            {235, 255, 242}, // accent_text
            {0, 210, 110},   // tag_green
            {38, 165, 102},  // tag_blue
            {210, 170, 70},  // tag_amber
            {0, 220, 130},   // success
            {245, 191, 66},  // warning
            {255, 90, 106},  // danger
            {1, 5, 3},       // log_bg
            {150, 245, 180}, // log_text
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

}  // namespace cerberus
