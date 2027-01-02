# 🎨 UI Kit Package | AniStar TV

UI Kit содержит тему, TV-компоненты и ресурсы для разработчиков feature, которым нужны единые стили и управление с пульта. Публичный импорт: `package:ui_kit/ui_kit.dart`.

```dart
import 'package:ui_kit/ui_kit.dart';
```

Ассеты и назначение изображений описаны в разделе [Ресурсы](#4-ресурсы). Основные UI-контракты описаны в [спецификации 11](../../../docs/specs/11_visual_system.md).

Ориентир взаимодействия и границы адаптации: [ADR-0008](../../../docs/adr/0008-youtube-tv-interaction-reference.md).

## 1. Использование и общая тема

| API | Назначение |
| --- | --- |
| `AppTheme`, `AppTypography` | Темы Manrope и общие/контентные типографические роли TV/mobile |
| `AppPalette`, `AppSpacing`, `AppRadii`, `AppSizes` | Семантические цвета, отступы, радиусы и общие размеры |
| `AppMotion` | Отдельные длительности, кривые и учёт системного уменьшения движения |
| `AppIcon`, `AppIconType` | Типизированные Lucide-иконки из общего шрифта `lucide_icons_flutter` |
| `AppButton`, `MediaCard`, `MediaCardBookmark` | Общие действия, карточки постера/широкого изображения/серии и метка подтверждённого избранного |
| `AppAvatar` | Изображение аккаунта с инициалами при отсутствии URI, загрузке или ошибке |
| `AppFocusBorder` | Общая цветовая анимация рамки фокуса с неизменной шириной и геометрией |
| `TvFocusable` | Обрабатывает OK, удержание, busy/enabled и состояние focus через `stateBuilder` |

Согласованные цвета, роли текста, геометрия и состояния описаны в [спецификации визуальной системы](../../../docs/specs/11_visual_system.md). Длительности и кривые принадлежат [спецификации анимаций](../../../docs/specs/08_motion.md); feature использует AppMotion вместо локальных duration/curve.

`AppTheme` подключает Manrope как семейство темы. Пакет содержит начертания 400, 500, 600, 700 и 800; их лицензия OFL находится в `assets/fonts/Manrope-OFL.txt`.

Пример иконки и общего действия; callback и состояние занятости передаёт feature:

```dart
const AppIcon(AppIconType.heart, semanticLabel: 'Добавить в избранное');

AppButton(
  label: 'Смотреть',
  onPressed: startPlayback,
  icon: const AppIcon(AppIconType.play),
  busy: isStarting,
)
```

`AppButton` сохраняет focus во время `busy` и отклоняет повторную активацию. `AppIconType` использует типизированные глифы Lucide.

`AppFocusBorder` рисует рамку без изменения layout. При уменьшении движения смена цвета происходит сразу.

## 2. Общие компоненты

| Компонент | Контракт |
| --- | --- |
| `MediaCard` | Нейтральная карточка `poster`, `landscape` или `episode`; caller передаёт подпись, изображение, метки и callback |
| `EpisodeCaption`, `MediaCardMetrics` | Нейтральная модель подписи серии и общий расчёт геометрии её карточки |
| `AppInputFrame`, `AppSectionHeader` | Рамка поля ввода и доступный адаптивный заголовок секции |
| `AppNetworkImage` | Загружает и кеширует переданный URI, ограничивает decode текущей геометрией/DPR и сохраняет fallback |
| `TvFocusable` | Обрабатывает OK, удержание, busy/enabled и состояние focus через `stateBuilder` |
| `TvFocusTile` | Общая рамка и геометрия для карточки или строки выбора; принимает состояния selected, enabled и busy |
| `AppChoiceTile` | Строка выбора с Semantics selected и размером, учитывающим системный масштаб текста |
| `AppActionSheet`, `TvSideSheet` | Общая панель; TV-панель удерживает focus, `closeOnLeft` управляет закрытием, `expandChild` растягивает дочернее содержимое |
| `TvPosterHero` | Доступный компонент перехода постера; переход из списка в полную карточку его не использует |
| `TvSkeleton`, `TvSkeletonBox` | Скелетоны без focus и содержательной Semantics |
| `TvStateView`, `TvProgressView` | Состояния empty/error/retry и progress; действие может быть busy или disabled через `actionBusy` и `actionEnabled`, а внешний `actionKey` сохраняет стабильную цель автоматизации |
| `TvBackdrop`, `TvHeaderSurface` | Общие фоны и поверхности заголовков |
| `AppMetadataBadge` | Неинтерактивная метка с доступной подписью |

Пример карточки:

```dart
MediaCard(
  label: anime.title,
  caption: anime.year?.toString(),
  imageUrl: anime.posterUri?.toString(),
  semanticLabel: anime.title,
  variant: MediaCardVariant.poster,
  onPressed: () => openAnime(anime.id),
)
```

`MediaCard` предоставляет общий вид и focus-state. Feature управляет лентой или сеткой, порядком, данными, маршрутом и действием. `showCaption: false` скрывает текстовую подпись, не скрывая изображение и доступное имя. `showBookmark: true` показывает декоративную закладку с сердцем для подтверждённого избранного; UI Kit не определяет статус аккаунта. Вариант `episode` показывает Play при фокусе и отметку текущей серии при выборе; активируется вся карточка. `episodeHeight` задаёт базовую высоту, которая может увеличиваться по тексту. `AppNetworkImage` может выполнять сетевую загрузку переданного URI; UI Kit не интерпретирует его как данные AniStar. UI Kit не импортирует features, domain-модели или repositories.

`AppAvatar` получает имя и необязательный `imageUrl`. Caller передаёт URI только после проверки владельца и состояния данных. При отсутствии URI, загрузке или ошибке картинки компонент показывает инициалы. Компонент не загружает метаданные профиля и не выбирает источник изображения.

У варианта `episode` узкое превью при ограниченной высоте может уменьшаться, сохраняя `16:9`; без ограничения высоты оно сохраняет естественную геометрию. Системный масштаб текста не ограничивается. Визуальный заголовок и подпись серии занимают не более двух строк, а Semantics сохраняет полное переданное `semanticLabel` или полные `label` и `caption` по умолчанию. Сеточная высота серий и одинаковая геометрия карточек/скелетонов описаны в [спецификации карточки аниме](../../../docs/specs/12_anime_details.md); общий визуальный контракт и детали адаптации — в [спецификации 11](../../../docs/specs/11_visual_system.md).

`TvFocusable.stateBuilder` передаёт focus, hover, pressed, enabled и busy. Долгое OK распознаётся через 550 мс, касание — через 600 мс; отмена жеста и потеря focus прерывают ожидание.

`MediaCard.showCaption` по умолчанию показывает подпись; при `false` скрывается только её текстовая плашка поверх изображения. Изображение, метки и семантическое имя карточки сохраняются.

`AppTypography` предоставляет общие и контентные роли TV/mobile. Системный `TextScaler` применяется Flutter один раз.

`AppSpacing` и `AppRadii` содержат отступы и радиусы. `AppSizes` содержит размеры контролов и пропорции карточек. Общие ТВ-токены находятся в [`app_sizes.dart`](lib/src/theme/app_sizes.dart): например, фиксированный `AppSizes.posterRatio` и вычисляемый `AppSizes.adaptiveTvControl`. Длительности и кривые находятся отдельно в `AppMotion`; `durationOf` возвращает нулевую длительность при выключенных системных анимациях или включённой accessible navigation.

### Sizer и адаптивные ТВ-размеры

Корневой `AppResponsiveRoot` создаёт один `Sizer` для приложения, маршрутов и модальных поверхностей. Виджеты читают Sizer только во время построения под этим корнем.

- `.w`, `.h` и `.vmin` задают геометрию от логического окна.
- Типографика TV использует масштаб логического окна `clamp(min(W/1280,H/720),0.91,2)`; телефон использует масштаб 1.
- Стиль текста принадлежит `AppTypography`, общие размеры контролов — `AppSizes` и `AppSpacing`, геометрия конкретного элемента — его виджету UIKit или feature.

`PlayerControlButton` передаёт действие и focus node в `AppButton`, который задаёт оформление и размеры видео-кнопки. Типографические роли определяет `AppTypography`.

Адаптивный вариант общих контролов включается явно (`AppButton.adaptiveTv`, `AppChoiceTile.adaptiveTv`) только на назначенных ТВ-поверхностях. Остальные вызовы сохраняют базовые метрики.

`AppInputFrame` оформляет переданное поле одним контуром фокуса и ошибки. `AppSectionHeader` размещает trailing рядом с заголовком или ниже при недостатке ширины.

`EpisodeCaption` формирует метку `Серия N`, скрывает повторяющее её описание для визуального текста и включает отметку просмотра в полную Semantics label. `MediaCardMetrics` рассчитывает высоту превью и области текста с теми же шириной, стилями, направлением и системным масштабом, которые используются при отображении карточки.

---

## 3. Как проверить

Тесты находятся в `test/packages/ui_kit/` и запускаются из корня:

```bash
fvm flutter test test/packages/ui_kit
```

Проверяем typography, image fallback, skeleton, состояния и клавиатурный focus. Размеры компонентных снимков задаёт их сцена. Экранный ТВ-эталон `GoldenProfile.tv` снимается в 960×540 logical pixels при DPR 1. Увеличенный ТВ-текст проверяется при 130%. Окно 1280×720 и оба значения DPR проверяются целевыми widget-тестами, а 640×360 — на адаптацию и overflow.

---

## 4. Ресурсы

Публичный импорт: `package:ui_kit/assets.dart`, где `Assets` отвечает за изображения и файлы, а `FontFamily` за шрифты. FlutterGen создаёт эти exports из `assets/images/` и `assets/fonts/`. Из корня workspace типизированные exports генерируются командой `fvm dart run melos run generate`, а нативные ресурсы на macOS — `fvm dart run melos run generate:branding`. Использование package assets и команды генерации описаны в [разработке и тестировании](../../../docs/05_development_and_testing.md#2-проверки-и-сборка) и [Melos tooling](../../../docs/melos_tooling.md#5-генерация-и-ресурсы).

| Исходник в `assets/images/` | Назначение |
| --- | --- |
| `anistar_logo.png` | Прозрачный RGBA-знак 1254×1254 для `AnistarLogo` на стартовом экране, входе и в TV-меню. Также используется для Android 12+ splash. |
| `anistar_launcher.png` | Изображение с фоном 1024×1024 для Android launcher и adaptive icon, а также iOS AppIcon |
| `anistar_tv_banner.png` | Баннер с фоном 1280×720 для Android TV launcher и splash до Android 12, а также iOS LaunchScreen |

В UI-знаке фон и промежутки между лучами прозрачны. Тёмная рамка кнопки play принадлежит самому знаку. Не заменяйте UI-знак launcher-изображением с фоном.

Android 12+ splash использует `android12splash_safe.xml`. Отступ 26% с каждой стороны помещает знак в круглую системную маску. Фон: `#101214`. Общий скрипт экспорта после генерации сохраняет ссылку на этот drawable в дневной и ночной LaunchTheme. iOS LaunchScreen использует `anistar_tv_banner.png` с `scaleAspectFit` и фоном `#101214`. В `Info.plist` сохранены портретная и альбомная ориентации Runner.

Настройка splash не задаёт ориентацию. Runner выбирает профиль TV/mobile. Android- и iOS-ресурсы генерируются общей командой `fvm dart run melos run generate:branding`; настройка описана в разделе [иконка, баннер и заставка](../../../docs/05_development_and_testing.md#8-иконка-android-tv-баннер-и-заставки-androidios).

[brand_assets_test.dart](../../../test/packages/ui_kit/brand_assets_test.dart) проверяет доступность package assets, прозрачность знака и размещение splash внутри маски во всех плотностях и обеих темах. Golden-снимки стартового экрана, входа и меню фиксируют знак на поверхностях приложения.

## 5. Навигация

- [Визуальная система](../../../docs/specs/11_visual_system.md) — цвета, роли текста, геометрия карточек и общие состояния.
- [Карточка аниме](../../../docs/specs/12_anime_details.md) — поведение частей, серий и основного действия.
- [TV-взаимодействие](../../../docs/specs/06_tv_interaction.md) — focus, активация и управление с пульта.
- [Анимации](../../../docs/specs/08_motion.md) — длительности, кривые и reduced motion.
- [ADR-0008](../../../docs/adr/0008-youtube-tv-interaction-reference.md) — ориентир поведения и границы адаптации.
- [Разработка и тестирование](../../../docs/05_development_and_testing.md) — использование package assets, генерация и настройка Android ресурсов.
