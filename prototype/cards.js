// Общие компоненты. Одни и те же функции вызывают index.html и components.html.
// Входные данные передаёт экран. Нет чтения настроек, сети или действий навигации.
(() => {
'use strict';
// UI Kit / AppIcon — единый компонент функциональных иконок ВСЕГО приложения.
// ОБЯЗАТЕЛЬНО ДЛЯ БУДУЩИХ ИИ: абсолютно ВСЕ иконки, которые рисует приложение,
// должны быть из Lucide и создаваться общим AppIcon (в прототипе — icon()).
// Это включает выход из аккаунта/приложения, закрытие, назад, подтверждение/отказ,
// системные действия, настройки, поиск, фильтры, навигацию, избранное, плеер,
// уведомления, загрузку, ошибки и пустые состояния — без исключений по типу экрана.
// Не использовать Material Icons, Cupertino Icons, emoji, символы текста вместо иконок
// или самодельные SVG. Для нового действия подобрать оригинальную иконку Lucide,
// добавить её в общую таблицу и указать соответствие LucideIcons.* для Flutter.
// Требование относится к UI приложения; нативные значки ОС приложение не подменяет.

// ОКОНЧАТЕЛЬНЫЙ ВЫБОР: Lucide https://lucide.dev/icons/ для всего приложения.
// Для будущих ИИ: это утверждённый единый набор, не временный вариант для сравнения.
// При разработке мигрировать ВСЕ функциональные иконки на lucide_icons_flutter,
// включая ТВ, будущую мобильную версию, плеер, диалоги и состояния ошибок.
// Переиспользовать AppIcon и соответствия ниже, не подключать другие семейства.
// В HTML используются SVG Lucide, во Flutter — иконочный шрифт указанного пакета.
// SVG lucide-static 1.60.0 (ISC) встроены в lucideIcons; лицензия: assets/lucide/LICENSE.
// Геометрия включена в таблицу ниже: нет CDN, загрузки шрифта или runtime fetch.
// Для будущих ИИ: мигрировать все экраны ТВ и телефона на lucide_icons_flutter:
// https://pub.dev/packages/lucide_icons_flutter (4.0.1, набор Lucide 1.60.0).
// В pubspec.yaml подключить пакет; import 'package:lucide_icons_flutter/lucide_icons.dart';
// Использовать Icon(LucideIcons.house), Icon(LucideIcons.heart) и т.д.
// Поле flutter в таблице — проверенное имя LucideIcons.*, name — имя SVG на lucide.dev.
// Не возвращать другие иконпаки/Material/Cupertino и не рисовать похожие SVG вручную.
// Переиспользовать AppIcon во всём UI: меню, фильтры, карточки, окна, плеер, ошибки.
// В web толщина --app-icon-stroke:2 для viewBox 24×24, цвет currentColor,
// размер --od-icon-size. Во Flutter использовать общий AppIcon с согласованным весом.
// SVG декоративный (aria-hidden); доступное имя сохранять на кнопке с действием.
// Логотип AniStar — изображение бренда, не функциональная иконка.
// Flutter-проект здесь не меняется: это требования миграции и соответствия компонентов.
// Семантика избранного: heartPlus — добавить, heartMinus — удалить,
// heart — раздел/сохранённый статус, heartOff — пустое избранное.
// Не использовать heartCrack (разбитое сердце) для обычного удаления из коллекции.
// Фильтры года/жанра/режиссёра используют общую Lucide list-filter (Flutter: listFilter).
const lucideIcons={
  "rotateScreen": {
    "name":"rotate-cw-square",
    "flutter":"rotateCwSquare",
    "svg":'<path d="M12 5H6a2 2 0 0 0-2 2v3" /><path d="m9 8 3-3-3-3" /><path d="M4 14v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2" />'
  },
  "filter": {
    "name": "list-filter",
    "flutter": "listFilter",
    "svg": "<path d=\"M2 5h20\" />\n  <path d=\"M6 12h12\" />\n  <path d=\"M9 19h6\" />"
  },
  "star": {
    "name": "star",
    "flutter": "star",
    "svg": "<path d=\"M11.525 2.295a.53.53 0 0 1 .95 0l2.31 4.679a2.123 2.123 0 0 0 1.595 1.16l5.166.756a.53.53 0 0 1 .294.904l-3.736 3.638a2.123 2.123 0 0 0-.611 1.878l.882 5.14a.53.53 0 0 1-.771.56l-4.618-2.428a2.122 2.122 0 0 0-1.973 0L6.396 21.01a.53.53 0 0 1-.77-.56l.881-5.139a2.122 2.122 0 0 0-.611-1.879L2.16 9.795a.53.53 0 0 1 .294-.906l5.165-.755a2.122 2.122 0 0 0 1.597-1.16z\" />"
  },
  "home": {
    "name": "house",
    "flutter": "house",
    "svg": "<path d=\"M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8\" />\n  <path d=\"M3 10a2 2 0 0 1 .709-1.528l7-6a2 2 0 0 1 2.582 0l7 6A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z\" />"
  },
  "heart": {
    "name": "heart",
    "flutter": "heart",
    "svg": "<path d=\"M2 9.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5c0 2.29-1.5 4-3 5.5l-5.492 5.313a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5\" />"
  },
  "grid": {
    "name": "layout-grid",
    "flutter": "layoutGrid",
    "svg": "<rect width=\"7\" height=\"7\" x=\"3\" y=\"3\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"14\" y=\"3\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"14\" y=\"14\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"3\" y=\"14\" rx=\"1\" />"
  },
  "back": {
    "name": "arrow-left",
    "flutter": "arrowLeft",
    "svg": "<path d=\"m12 19-7-7 7-7\" />\n  <path d=\"M19 12H5\" />"
  },
  "arrow": {
    "name": "chevron-right",
    "flutter": "chevronRight",
    "svg": "<path d=\"m9 18 6-6-6-6\" />"
  },
  "play": {
    "name": "play",
    "flutter": "play",
    "svg": "<path d=\"M5 5a2 2 0 0 1 3.008-1.728l11.997 6.998a2 2 0 0 1 .003 3.458l-12 7A2 2 0 0 1 5 19z\" />"
  },
  "pause": {
    "name": "pause",
    "flutter": "pause",
    "svg": "<rect x=\"14\" y=\"3\" width=\"5\" height=\"18\" rx=\"1\" />\n  <rect x=\"5\" y=\"3\" width=\"5\" height=\"18\" rx=\"1\" />"
  },
  "search": {
    "name": "search",
    "flutter": "search",
    "svg": "<path d=\"m21 21-4.34-4.34\" />\n  <circle cx=\"11\" cy=\"11\" r=\"8\" />"
  },
  "close": {
    "name": "x",
    "flutter": "x",
    "svg": "<path d=\"M18 6 6 18\" />\n  <path d=\"m6 6 12 12\" />"
  },
  "check": {
    "name": "check",
    "flutter": "check",
    "svg": "<path d=\"M20 6 9 17l-5-5\" />"
  },
  "refresh": {
    "name": "refresh-cw",
    "flutter": "refreshCw",
    "svg": "<path d=\"M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8\" />\n  <path d=\"M21 3v5h-5\" />\n  <path d=\"M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16\" />\n  <path d=\"M8 16H3v5\" />"
  },
  "rotate": {
    "name": "smartphone",
    "flutter": "smartphone",
    "svg": "<rect width=\"14\" height=\"20\" x=\"5\" y=\"2\" rx=\"2\" ry=\"2\" />\n  <path d=\"M12 18h.01\" />"
  },
  "rewind": {
    "name": "rewind",
    "flutter": "rewind",
    "svg": "<path d=\"M12 6a2 2 0 0 0-3.414-1.414l-6 6a2 2 0 0 0 0 2.828l6 6A2 2 0 0 0 12 18z\" />\n  <path d=\"M22 6a2 2 0 0 0-3.414-1.414l-6 6a2 2 0 0 0 0 2.828l6 6A2 2 0 0 0 22 18z\" />"
  },
  "forward": {
    "name": "fast-forward",
    "flutter": "fastForward",
    "svg": "<path d=\"M12 6a2 2 0 0 1 3.414-1.414l6 6a2 2 0 0 1 0 2.828l-6 6A2 2 0 0 1 12 18z\" />\n  <path d=\"M2 6a2 2 0 0 1 3.414-1.414l6 6a2 2 0 0 1 0 2.828l-6 6A2 2 0 0 1 2 18z\" />"
  },
  "list": {
    "name": "list",
    "flutter": "list",
    "svg": "<path d=\"M3 5h.01\" />\n  <path d=\"M3 12h.01\" />\n  <path d=\"M3 19h.01\" />\n  <path d=\"M8 5h13\" />\n  <path d=\"M8 12h13\" />\n  <path d=\"M8 19h13\" />"
  },
  "logout": {
    "name": "log-out",
    "flutter": "logOut",
    "svg": "<path d=\"m16 17 5-5-5-5\" />\n  <path d=\"M21 12H9\" />\n  <path d=\"M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4\" />"
  },
  "user": {
    "name": "user",
    "flutter": "user",
    "svg": "<path d=\"M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2\" />\n  <circle cx=\"12\" cy=\"7\" r=\"4\" />"
  },
  "info": {
    "name": "info",
    "flutter": "info",
    "svg": "<circle cx=\"12\" cy=\"12\" r=\"10\" />\n  <path d=\"M12 16v-4\" />\n  <path d=\"M12 8h.01\" />"
  },
  "heartPlus": {
    "name": "heart-plus",
    "flutter": "heartPlus",
    "svg": "<path d=\"m14.479 19.374-.971.939a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5a5.2 5.2 0 0 1-.219 1.49\" />\n  <path d=\"M15 15h6\" />\n  <path d=\"M18 12v6\" />"
  },
  "heartMinus": {
    "name": "heart-minus",
    "flutter": "heartMinus",
    "svg": "<path d=\"m14.876 18.99-1.368 1.323a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5a5.2 5.2 0 0 1-.244 1.572\" />\n  <path d=\"M15 15h6\" />"
  },
  "heartOff": {
    "name": "heart-off",
    "flutter": "heartOff",
    "svg": "<path d=\"M10.5 4.893a5.5 5.5 0 0 1 1.091.931.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5c0 1.872-1.002 3.356-2.187 4.655\" />\n  <path d=\"m16.967 16.967-3.459 3.346a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 2.747-4.761\" />\n  <path d=\"m2 2 20 20\" />"
  },
  "previous": {
    "name": "skip-back",
    "flutter": "skipBack",
    "svg": "<path d=\"M17.971 4.285A2 2 0 0 1 21 6v12a2 2 0 0 1-3.029 1.715l-9.997-5.998a2 2 0 0 1-.003-3.432z\" />\n  <path d=\"M3 20V4\" />"
  },
  "next": {
    "name": "skip-forward",
    "flutter": "skipForward",
    "svg": "<path d=\"M21 4v16\" />\n  <path d=\"M6.029 4.285A2 2 0 0 0 3 6v12a2 2 0 0 0 3.029 1.715l9.997-5.998a2 2 0 0 0 .003-3.432z\" />"
  },
  "seekBack": {
    "name": "rotate-ccw",
    "flutter": "rotateCcw",
    "svg": "<path d=\"M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8\" />\n  <path d=\"M3 3v5h5\" />"
  },
  "seekForward": {
    "name": "rotate-cw",
    "flutter": "rotateCw",
    "svg": "<path d=\"M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8\" />\n  <path d=\"M21 3v5h-5\" />"
  },
  "episodeList": {
    "name": "list-video",
    "flutter": "listVideo",
    "svg": "<path d=\"M21 5H3\" />\n  <path d=\"M10 12H3\" />\n  <path d=\"M10 19H3\" />\n  <path d=\"M15 12.003a1 1 0 0 1 1.517-.859l4.997 2.997a1 1 0 0 1 0 1.718l-4.997 2.997a1 1 0 0 1-1.517-.86z\" />"
  },
  "eye": {
    "name": "eye",
    "flutter": "eye",
    "svg": "<path d=\"M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0\" />\n  <circle cx=\"12\" cy=\"12\" r=\"3\" />"
  },
  "eyeOff": {
    "name": "eye-off",
    "flutter": "eyeOff",
    "svg": "<path d=\"M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49\" />\n  <path d=\"M14.084 14.158a3 3 0 0 1-4.242-4.242\" />\n  <path d=\"M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143\" />\n  <path d=\"m2 2 20 20\" />"
  },
  "loading": {
    "name": "loader-circle",
    "flutter": "loaderCircle",
    "svg": "<path d=\"M21 12a9 9 0 1 1-6.219-8.56\" />"
  },
  "alert": {
    "name": "circle-alert",
    "flutter": "circleAlert",
    "svg": "<circle cx=\"12\" cy=\"12\" r=\"10\" />\n  <line x1=\"12\" x2=\"12\" y1=\"8\" y2=\"12\" />\n  <line x1=\"12\" x2=\"12.01\" y1=\"16\" y2=\"16\" />"
  }
};
Object.assign(lucideIcons,{"arrow-down":{"name":"arrow-down","flutter":"arrowDown","svg":"<path d=\"M12 5v14\" />\n  <path d=\"m19 12-7 7-7-7\" />"},"arrow-left":{"name":"arrow-left","flutter":"arrowLeft","svg":"<path d=\"m12 19-7-7 7-7\" />\n  <path d=\"M19 12H5\" />"},"arrow-up":{"name":"arrow-up","flutter":"arrowUp","svg":"<path d=\"m5 12 7-7 7 7\" />\n  <path d=\"M12 19V5\" />"},"check":{"name":"check","flutter":"check","svg":"<path d=\"M20 6 9 17l-5-5\" />"},"chevron-right":{"name":"chevron-right","flutter":"chevronRight","svg":"<path d=\"m9 18 6-6-6-6\" />"},"circle-alert":{"name":"circle-alert","flutter":"circleAlert","svg":"<circle cx=\"12\" cy=\"12\" r=\"10\" />\n  <line x1=\"12\" x2=\"12\" y1=\"8\" y2=\"12\" />\n  <line x1=\"12\" x2=\"12.01\" y1=\"16\" y2=\"16\" />"},"eye-off":{"name":"eye-off","flutter":"eyeOff","svg":"<path d=\"M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49\" />\n  <path d=\"M14.084 14.158a3 3 0 0 1-4.242-4.242\" />\n  <path d=\"M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143\" />\n  <path d=\"m2 2 20 20\" />"},"eye":{"name":"eye","flutter":"eye","svg":"<path d=\"M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0\" />\n  <circle cx=\"12\" cy=\"12\" r=\"3\" />"},"fast-forward":{"name":"fast-forward","flutter":"fastForward","svg":"<path d=\"M12 6a2 2 0 0 1 3.414-1.414l6 6a2 2 0 0 1 0 2.828l-6 6A2 2 0 0 1 12 18z\" />\n  <path d=\"M2 6a2 2 0 0 1 3.414-1.414l6 6a2 2 0 0 1 0 2.828l-6 6A2 2 0 0 1 2 18z\" />"},"funnel":{"name":"funnel","flutter":"funnel","svg":"<path d=\"M10 20a1 1 0 0 0 .553.895l2 1A1 1 0 0 0 14 21v-7a2 2 0 0 1 .517-1.341L21.74 4.67A1 1 0 0 0 21 3H3a1 1 0 0 0-.742 1.67l7.225 7.989A2 2 0 0 1 10 14z\" />"},"heart-minus":{"name":"heart-minus","flutter":"heartMinus","svg":"<path d=\"m14.876 18.99-1.368 1.323a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5a5.2 5.2 0 0 1-.244 1.572\" />\n  <path d=\"M15 15h6\" />"},"heart-off":{"name":"heart-off","flutter":"heartOff","svg":"<path d=\"M10.5 4.893a5.5 5.5 0 0 1 1.091.931.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5c0 1.872-1.002 3.356-2.187 4.655\" />\n  <path d=\"m16.967 16.967-3.459 3.346a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 2.747-4.761\" />\n  <path d=\"m2 2 20 20\" />"},"heart-plus":{"name":"heart-plus","flutter":"heartPlus","svg":"<path d=\"m14.479 19.374-.971.939a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5a5.2 5.2 0 0 1-.219 1.49\" />\n  <path d=\"M15 15h6\" />\n  <path d=\"M18 12v6\" />"},"heart":{"name":"heart","flutter":"heart","svg":"<path d=\"M2 9.5a5.5 5.5 0 0 1 9.591-3.676.56.56 0 0 0 .818 0A5.49 5.49 0 0 1 22 9.5c0 2.29-1.5 4-3 5.5l-5.492 5.313a2 2 0 0 1-3 .019L5 15c-1.5-1.5-3-3.2-3-5.5\" />"},"house":{"name":"house","flutter":"house","svg":"<path d=\"M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8\" />\n  <path d=\"M3 10a2 2 0 0 1 .709-1.528l7-6a2 2 0 0 1 2.582 0l7 6A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z\" />"},"info":{"name":"info","flutter":"info","svg":"<circle cx=\"12\" cy=\"12\" r=\"10\" />\n  <path d=\"M12 16v-4\" />\n  <path d=\"M12 8h.01\" />"},"layout-grid":{"name":"layout-grid","flutter":"layoutGrid","svg":"<rect width=\"7\" height=\"7\" x=\"3\" y=\"3\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"14\" y=\"3\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"14\" y=\"14\" rx=\"1\" />\n  <rect width=\"7\" height=\"7\" x=\"3\" y=\"14\" rx=\"1\" />"},"list-filter":{"name":"list-filter","flutter":"listFilter","svg":"<path d=\"M2 5h20\" />\n  <path d=\"M6 12h12\" />\n  <path d=\"M9 19h6\" />"},"list-video":{"name":"list-video","flutter":"listVideo","svg":"<path d=\"M21 5H3\" />\n  <path d=\"M10 12H3\" />\n  <path d=\"M10 19H3\" />\n  <path d=\"M15 12.003a1 1 0 0 1 1.517-.859l4.997 2.997a1 1 0 0 1 0 1.718l-4.997 2.997a1 1 0 0 1-1.517-.86z\" />"},"list":{"name":"list","flutter":"list","svg":"<path d=\"M3 5h.01\" />\n  <path d=\"M3 12h.01\" />\n  <path d=\"M3 19h.01\" />\n  <path d=\"M8 5h13\" />\n  <path d=\"M8 12h13\" />\n  <path d=\"M8 19h13\" />"},"loader-circle":{"name":"loader-circle","flutter":"loaderCircle","svg":"<path d=\"M21 12a9 9 0 1 1-6.219-8.56\" />"},"log-in":{"name":"log-in","flutter":"logIn","svg":"<path d=\"m10 17 5-5-5-5\" />\n  <path d=\"M15 12H3\" />\n  <path d=\"M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4\" />"},"log-out":{"name":"log-out","flutter":"logOut","svg":"<path d=\"m16 17 5-5-5-5\" />\n  <path d=\"M21 12H9\" />\n  <path d=\"M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4\" />"},"pause":{"name":"pause","flutter":"pause","svg":"<rect x=\"14\" y=\"3\" width=\"5\" height=\"18\" rx=\"1\" />\n  <rect x=\"5\" y=\"3\" width=\"5\" height=\"18\" rx=\"1\" />"},"play":{"name":"play","flutter":"play","svg":"<path d=\"M5 5a2 2 0 0 1 3.008-1.728l11.997 6.998a2 2 0 0 1 .003 3.458l-12 7A2 2 0 0 1 5 19z\" />"},"refresh-cw":{"name":"refresh-cw","flutter":"refreshCw","svg":"<path d=\"M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8\" />\n  <path d=\"M21 3v5h-5\" />\n  <path d=\"M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16\" />\n  <path d=\"M8 16H3v5\" />"},"rewind":{"name":"rewind","flutter":"rewind","svg":"<path d=\"M12 6a2 2 0 0 0-3.414-1.414l-6 6a2 2 0 0 0 0 2.828l6 6A2 2 0 0 0 12 18z\" />\n  <path d=\"M22 6a2 2 0 0 0-3.414-1.414l-6 6a2 2 0 0 0 0 2.828l6 6A2 2 0 0 0 22 18z\" />"},"rotate-ccw":{"name":"rotate-ccw","flutter":"rotateCcw","svg":"<path d=\"M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8\" />\n  <path d=\"M3 3v5h5\" />"},"rotate-cw-square":{"name":"rotate-cw-square","flutter":"rotateCwSquare","svg":"<path d=\"M12 5H6a2 2 0 0 0-2 2v3\" />\n  <path d=\"m9 8 3-3-3-3\" />\n  <path d=\"M4 14v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2\" />"},"rotate-cw":{"name":"rotate-cw","flutter":"rotateCw","svg":"<path d=\"M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8\" />\n  <path d=\"M21 3v5h-5\" />"},"search":{"name":"search","flutter":"search","svg":"<path d=\"m21 21-4.34-4.34\" />\n  <circle cx=\"11\" cy=\"11\" r=\"8\" />"},"share-2":{"name":"share-2","flutter":"share2","svg":"<circle cx=\"18\" cy=\"5\" r=\"3\" />\n  <circle cx=\"6\" cy=\"12\" r=\"3\" />\n  <circle cx=\"18\" cy=\"19\" r=\"3\" />\n  <line x1=\"8.59\" x2=\"15.42\" y1=\"13.51\" y2=\"17.49\" />\n  <line x1=\"15.41\" x2=\"8.59\" y1=\"6.51\" y2=\"10.49\" />"},"skip-back":{"name":"skip-back","flutter":"skipBack","svg":"<path d=\"M17.971 4.285A2 2 0 0 1 21 6v12a2 2 0 0 1-3.029 1.715l-9.997-5.998a2 2 0 0 1-.003-3.432z\" />\n  <path d=\"M3 20V4\" />"},"skip-forward":{"name":"skip-forward","flutter":"skipForward","svg":"<path d=\"M21 4v16\" />\n  <path d=\"M6.029 4.285A2 2 0 0 0 3 6v12a2 2 0 0 0 3.029 1.715l9.997-5.998a2 2 0 0 0 .003-3.432z\" />"},"smartphone":{"name":"smartphone","flutter":"smartphone","svg":"<rect width=\"14\" height=\"20\" x=\"5\" y=\"2\" rx=\"2\" ry=\"2\" />\n  <path d=\"M12 18h.01\" />"},"star":{"name":"star","flutter":"star","svg":"<path d=\"M11.525 2.295a.53.53 0 0 1 .95 0l2.31 4.679a2.123 2.123 0 0 0 1.595 1.16l5.166.756a.53.53 0 0 1 .294.904l-3.736 3.638a2.123 2.123 0 0 0-.611 1.878l.882 5.14a.53.53 0 0 1-.771.56l-4.618-2.428a2.122 2.122 0 0 0-1.973 0L6.396 21.01a.53.53 0 0 1-.77-.56l.881-5.139a2.122 2.122 0 0 0-.611-1.879L2.16 9.795a.53.53 0 0 1 .294-.906l5.165-.755a2.122 2.122 0 0 0 1.597-1.16z\" />"},"user":{"name":"user","flutter":"user","svg":"<path d=\"M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2\" />\n  <circle cx=\"12\" cy=\"7\" r=\"4\" />"},"x":{"name":"x","flutter":"x","svg":"<path d=\"M18 6 6 18\" />\n  <path d=\"m6 6 12 12\" />"},"login":{"name":"log-in","flutter":"logIn","svg":"<path d=\"m10 17 5-5-5-5\" />\n  <path d=\"M15 12H3\" />\n  <path d=\"M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4\" />"},"file":{"name":"list","flutter":"list","svg":"<path d=\"M3 5h.01\" />\n  <path d=\"M3 12h.01\" />\n  <path d=\"M3 19h.01\" />\n  <path d=\"M8 5h13\" />\n  <path d=\"M8 12h13\" />\n  <path d=\"M8 19h13\" />"},"share":{"name":"share-2","flutter":"share2","svg":"<circle cx=\"18\" cy=\"5\" r=\"3\" />\n  <circle cx=\"6\" cy=\"12\" r=\"3\" />\n  <circle cx=\"18\" cy=\"19\" r=\"3\" />\n  <line x1=\"8.59\" x2=\"15.42\" y1=\"13.51\" y2=\"17.49\" />\n  <line x1=\"15.41\" x2=\"8.59\" y1=\"6.51\" y2=\"10.49\" />"},"up":{"name":"arrow-up","flutter":"arrowUp","svg":"<path d=\"m5 12 7-7 7 7\" />\n  <path d=\"M12 19V5\" />"},"down":{"name":"arrow-down","flutter":"arrowDown","svg":"<path d=\"M12 5v14\" />\n  <path d=\"m19 12-7 7-7-7\" />"},"seekBack":{"name":"rotate-ccw","flutter":"rotateCcw","svg":"<path d=\"M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8\" />\n  <path d=\"M3 3v5h5\" />"},"seekForward":{"name":"rotate-cw","flutter":"rotateCw","svg":"<path d=\"M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8\" />\n  <path d=\"M21 3v5h-5\" />"}});
lucideIcons.playerSettings={name:'settings-2',flutter:'settings2',svg:'<path d="M20 7h-9M5 7H4m16 10h-1m-6 0H4"/><circle cx="8" cy="7" r="3"/><circle cx="16" cy="17" r="3"/>'};
lucideIcons.nowPlaying={name:'audio-lines',flutter:'audioLines',svg:'<path d="M4 10v4M8 5v14M12 8v8M16 3v18M20 9v6"/>'};
const icon=n=>{
  const entry=lucideIcons[n]||lucideIcons.info;
  return `<svg class="od-icon lucide-icon" data-lucide="${entry.name}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${entry.svg}</svg>`;
};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

// UI Kit / ActionButton: один уникальный focus key на узел. Явный ключ
// важнее action: у ссылок сезонов и пунктов панелей ключи различаются.
// Не дублировать data-focus в HTML — браузер сохраняет первый атрибут.
// Flutter: один стабильный FocusNode/ValueKey для конкретного действия.
function button(action,label,ic='',cls='btn',attrs=''){
  const key=attrs.match(/\bdata-focus="([^"]*)"/)?.[1]??action;
  const rest=attrs.replace(/\s*\bdata-focus="[^"]*"/g,'');
  return `<button type="button" class="${cls}" data-action="${action}" data-focus="${esc(key)}" ${rest}>${ic?icon(ic):''}<span>${label}</span></button>`;
}

// Один выбор = фиксированное место Lucide-check слева + подпись рядом.
// Не использовать space-between: он разносит галочку и текст по краям строки.
function choice(action,label,selected,value,focusKey,disabled=false){
  return `<button class="sheet-option choice" data-action="${action}" data-value="${value}" data-focus="${focusKey}" aria-pressed="${selected}" ${disabled?'disabled':''}><span class="choice-mark" aria-hidden="true">${selected?icon('check'):''}</span><span class="choice-label">${esc(label)}</span></button>`;
}

// Приложение и справочник используют одинаковую разметку отдельных элементов.
function searchField(draft='',validation=''){
  return `<div class="search-field od-field od-fill">
    <label class="sr-only" for="search-query">Название аниме</label>
    <div class="search-input-row od-row">
      <input class="od-fill" id="search-query" name="query" type="search" placeholder="Название аниме" autocomplete="off" enterkeyhint="search" data-focus="search-query" aria-describedby="search-input-error" aria-invalid="${!!validation}" value="${esc(draft)}">
      <button type="button" class="btn search-icon-button od-fixed" data-action="search-clear" data-focus="search-clear" aria-label="Очистить запрос" ${draft?'':'disabled'}>${icon('close')}</button>
    </div>
    <span id="search-input-error" class="search-input-error" role="alert">${esc(validation)}</span>
  </div>`;
}
function loginField(secret=false,id=secret?'password':'username'){
  const field=esc(id);
  return `<div class="field">
    <label for="${field}">${secret?'Пароль':'Логин'}</label>
    ${secret?`<div class="password-field">
      <input id="${field}" data-focus="${field}" type="password" autocomplete="new-password" enterkeyhint="go" required aria-describedby="${field}-error">
      <button class="btn password-visibility" type="button" data-action="toggle-password" data-focus="toggle-password" aria-label="Показать пароль" aria-pressed="false">${icon('eye')}</button>
    </div>`:`<input id="${field}" data-focus="${field}" autocomplete="off" enterkeyhint="next" autocapitalize="none" spellcheck="false" required aria-describedby="${field}-error">`}
    <span id="${field}-error" class="error" aria-live="polite"></span>
  </div>`;
}
function togglePasswordVisibility(){
  const input=document.getElementById('password'),control=document.querySelector('[data-action="toggle-password"]');
  if(!input||!control)return;
  const reveal=input.type==='password';input.type=reveal?'text':'password';
  control.innerHTML=icon(reveal?'eyeOff':'eye');
  control.setAttribute('aria-label',reveal?'Скрыть пароль':'Показать пароль');
  control.setAttribute('aria-pressed',String(reveal));
}

const seekStep=10;
function formatTime(n,withHours=false){
  n=Math.max(0,Math.floor(Number(n)||0));
  const pad=value=>String(value).padStart(2,'0');
  const minutes=Math.floor(n/60);
  return (withHours||minutes>=60?Math.floor(minutes/60)+':'+pad(minutes%60):minutes)+':'+pad(n%60);
}
function seekOffset(target,origin,duration){
  const seconds=Math.floor(target)-Math.floor(origin);
  const delta=Math.abs(seconds),sign=seconds<0?'−':'+';
  const neutral=target===0?'Начало':target===duration?'Конец':'0\u00a0с';
  return seconds?sign+(delta<60?delta+'\u00a0с':formatTime(delta)):neutral;
}
function seekControl(direction){
  const back=direction==='rewind';
  return playerControl(direction,(back?'Назад':'Вперёд')+' на '+seekStep+' секунд',back?'seekBack':'seekForward');
}
function playerControl(action,label,ic,attrs=''){
  const seconds=action==='rewind'||action==='forward';
  const glyph=seconds?`<span class="seek-dial" aria-hidden="true">${icon(ic)}<b>${seekStep}</b></span>`:icon(ic);
  return `<button type="button" class="btn player-control player-frame" data-action="${action}" data-focus="${action}" aria-label="${esc(label)}" title="${esc(label)}" ${attrs}>${glyph}</button>`;
}
function seekLine(){
  return `<div class="seek-line">
    <input aria-label="Позиция воспроизведения" class="timeline" data-focus="timeline" id="timeline" type="range" min="0" max="1" step="any" value="0" disabled>
    <div class="seek-track" aria-hidden="true"><span class="seek-buffer"></span><span class="seek-fill"></span></div>
    <span class="seek-origin" aria-hidden="true"></span>
    <span class="seek-thumb" aria-hidden="true"></span>
    <div class="seek-callout" aria-hidden="true"><span class="seek-time"></span><span class="seek-offset"></span></div>
  </div>`;
}

// Нормализуем только представление. Строка публикации не определяет доступность серии.
function releaseNotice(c){
  return (c.updateText||'').replace(/\s+(?:с\s+)?русской озвучкой[.!]?\s*$/i,'')
    .replace(/^Добавлена (\d+) \(заключительная\) серия/i,'Финальная серия · $1')
    .replace(/^Добавлена (\d+) серия/i,'Добавлена $1-я серия').trim();
}

function releaseLine(c){
  const update=releaseNotice(c);
  if(!update&&!c.publishedAt)return '';
  return `<div class="tv-release">${update?`<strong>${esc(update)}</strong>`:''}${c.publishedAt?`<span>${esc(c.publishedAt)}</span>`:''}</div>`;
}

// Каждый глиф попадает в справочник один раз, даже если у него несколько ролей.
function iconCatalog(){
  const byName=new Map();
  for(const [key,{name,flutter}] of Object.entries(lucideIcons)){
    if(!byName.has(name))byName.set(name,{name,flutter,keys:[]});
    byName.get(name).keys.push(key);
  }
  return [...byName.values()];
}

// Brand is a static native UI Kit component; app exit is Android root Back.
function brand(){
  // lib/packages/ui_kit: AnistarLogo/LoginBrand. Логотип не запускает выход.
  return '<div class="brand"><img src="assets/anistar-logo.png" width="1254" height="1254" alt=""><span>AniStar <em>TV</em></span></div>';
}

// MediaCard / FavoriteRibbon: полупрозрачная закладка, свисающая от верхнего края.
// SVG ниже — декоративная форма подложки, не альтернативная функциональная иконка.
// Сверху прямой край без скруглений; только нижние кончики и вырез смягчены примерно на 4px.
// Верх должен прилегать к краю постера как закладка. Сердце остаётся непрозрачным.
// Скруглять нужно и нижние кончики/вырез в самом path: border-radius не меняет контур SVG.
// Сердце внутри всегда берём из общего Lucide AppIcon. Это статус, не отдельная кнопка.
function favoriteRibbon(){
  return `<span class="badge media-card-favorite" aria-label="В избранном"><svg class="favorite-ribbon-shape" viewBox="0 0 36 48" width="36" height="48" aria-hidden="true" focusable="false"><path d="M0 0h36v42q0 5-4 3l-12-6q-2-1-4 0L4 45q-4 2-4-3V0Z"/></svg>${icon('heart')}</span>`;
}
// Связываем номер и сезон в подписи, не меняя исходные данные для поиска.
function displayTitle(title){
  return title.replace(/\s+(\d+)\s+сезон$/iu,'\u00a0· $1\u00a0сезон');
}
function mediaCard({title,image='',imageWidth=225,imageHeight=350,variant='poster',id=null,action='detail',focusKey='',saved=false,genre=null,selected=false,rating=null,cardClass=''}){
  // Не отрываем короткие предлоги и номер сезона в узкой подписи.
  title=displayTitle(title).replace(/\u00a0· /u,' ').replace(/(^|\s)([вкисоау]) /giu,'$1$2\u00a0');
  const attrs=`type="button" data-action="${esc(action)}" data-focus="${esc(focusKey||action)}" ${id!==null?`data-id="${esc(id)}"`:''} ${genre!==null?`data-genre="${esc(genre)}"`:''}`;
  // Shared TV/mobile poster overlays. Data and favorite state have one producer;
  // parents control dimensions via CSS variables, never a second card template.
  const rated=Number.isFinite(rating)&&rating>=0&&rating<=10;
  const score=rated?`<span class="media-card-rating" aria-label="Рейтинг ${rating.toFixed(1).replace('.',',')} из 10">${icon('star')}<span>${rating.toFixed(1).replace('.',',')}</span></span>`:'';
  const accessible=[title,rated?'Рейтинг '+rating.toFixed(1).replace('.',',')+' из 10':'',saved?'В избранном':''].filter(Boolean).join('. ');
  const content=`<span class="poster-wrap"><img class="od-media" loading="lazy" decoding="async" src="${esc(image)}" width="${imageWidth}" height="${imageHeight}" alt="">${score}${saved?favoriteRibbon():''}<span class="poster-title"><span class="od-clamp-2">${esc(title)}</span></span></span>`;
  // Card tap opens the title. No per-card menu button; saved status is passive.
  // Favorite actions remain in title details / the existing long-press sheet.
  return `<div class="native-media-item"> <button class="ui-media-card anime-card media-tile od-tile poster-card${variant==='landscape'?' ui-media-card--landscape':''}${cardClass?' '+esc(cardClass):''}${selected?' is-selected':''}" ${attrs} aria-label="${esc(accessible)}">${content}</button></div>`;
}
function genreCard(g,i){
  return mediaCard({title:g.name,image:g.image,imageWidth:g.width,imageHeight:g.height,
    variant:'landscape',action:'genre',genre:g.name,focusKey:'genre-'+i});
}

// Снимок доступности не меняем. Для двух сериалов взяты кадры AniStar из
// поля image для уже имеющихся номеров. Адрес видео и аккаунт для этого не нужны.
const stillCounts={'site-11072':7,'site-10989':18};
function episodePreview(a,n,record){
  if(record?.preview)return record.preview;
  return Number.isInteger(n)&&n>0&&n<=stillCounts[a.id]?`assets/episodes/${a.id}-${n}.jpg`:'';
}
function episodeTile(a,n,{picker=false,current=false,seen=false}={}){
  const record=a.episodeRecords?.find(e=>e.number===n);
  const title=record?.title?.trim(),caption=title&&title.replace(/\s+/g,' ').toLocaleLowerCase('ru')!=='серия '+n?title:'';
  const action=picker?'select-player-episode':'play';
  const image=episodePreview(a,n,record);
  const classes=['anime-card','media-tile','episode-tile',image?'with-still':'number-only',
    String(n).length>=4?'long-number':'',seen?'is-watched':'',current?'is-current-episode':''].filter(Boolean).join(' ');
  const label=['Серия '+n,caption,seen?'просмотрено':'',current?'в плеере':''].filter(Boolean).join(', ');
  return `<button type="button" class="${classes}" data-focus="episode-${n}" data-action="${action}"
    data-id="${esc(a.id)}" data-episode="${n}" ${current?'aria-current="step"':''} aria-label="${esc(label)}">
    ${image?`<span class="ep-still"><img src="${esc(image)}" width="${record?.previewWidth||640}" height="${record?.previewHeight||360}" alt="" loading="lazy" decoding="async"></span>`:''}
    <span class="ep-name">
      <strong class="ep-id"><span class="ep-word">Серия </span><span class="ep-zero">${n<10?'0':''}</span>${n}</strong>
      ${caption?`<span class="ep-caption">${esc(caption)}</span>`:''}
    </span>
    <span class="ep-icon" aria-hidden="true">${icon(current?'nowPlaying':'play')}</span>
    ${seen?`<span class="ep-seen" aria-hidden="true">${icon('check')}</span>`:''}
  </button>`;
}

document.addEventListener('error',event=>{
  const image=event.target;
  if(!(image instanceof HTMLImageElement))return;
  const episode=image.closest('.episode-tile');
  if(episode){
    episode.classList.add('no-image');image.remove();
    return;
  }
  const art=image.closest('.poster-card,.home-feature-backdrop,.detail-backdrop');
  if(art)art.classList.add('asset-missing');
  else image.hidden=true;
},true);

// На первом движении при входе в окно movementX и movementY могут быть
// нулевыми. Сравниваем координаты, чтобы прокрутка под неподвижным курсором
// не меняла выбор пульта.
function onCardHover(root,select){
  let x,y;
  root.addEventListener('pointermove',event=>{
    if(event.pointerType!=='mouse')return;
    const moved=x!==event.clientX||y!==event.clientY;
    x=event.clientX;y=event.clientY;
    if(!moved||event.buttons||!matchMedia('(min-width:1024px)').matches)return;
    const card=event.target.closest('button.media-tile');
    if(!card||card===document.activeElement)return;
    const b=card.getBoundingClientRect();
    if(b.left<0||b.right>innerWidth+1||b.top<0||b.bottom>innerHeight+1)return;
    select(card);
  },{passive:true});
}

window.AniStarUI=Object.freeze({icon,iconCatalog,esc,brand,button,choice,playerControl,seekControl,seekStep,formatTime,seekOffset,seekLine,searchField,loginField,togglePasswordVisibility,releaseLine,releaseNotice,displayTitle,mediaCard,favoriteRibbon,genreCard,episodeTile,onCardHover});
})();
