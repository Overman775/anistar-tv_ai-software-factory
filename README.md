# 📺 AniStar TV + AI Software Factory

**AniStar TV — личный некоммерческий пет-проект:** неофициальный клиент AniStar на Flutter для Android TV и телефонов. Проект также собирает и запускает dev/prod на iPhone Simulator; полноценная поддержка iOS и iPad не заявлена.

Здесь можно познакомиться и с приложением для просмотра аниме, и с **AI Software Factory** — организацией разработки с AI-агентами на примере этого проекта.

Приложение позволяет найти аниме, выбрать серию и смотреть её на телевизоре или телефоне.

![Гостевой каталог AniStar TV на Android TV с загруженными постерами и названиями аниме](docs/images/catalog-tv.webp)

*Гостевой каталог с реальными данными AniStar. Снимок работающей release-сборки на эмуляторе Android TV, 22 октября 2026 года. WebP: 1280 × 720, качество 82, 84 КБ.*

## ✨ Что умеет приложение

- Каталог, жанры, переходы по меткам и сортировка выдачи сайта.
- Поиск аниме по выдаче AniStar и локальная история запросов.
- Избранное и отметки просмотренных серий, связанные с аккаунтом AniStar.
- Нативное HLS-воспроизведение, выбор серии и доступного качества, перемотка и пауза.
- Управление с пульта или касаниями экрана.
- Автоматический поиск доступного зеркала и переключение при отказе.

Гостевой режим открывает публичные каталог, поиск и доступное сайтом воспроизведение. Для избранного и истории просмотренных серий нужен аккаунт AniStar. Данные и видео загружаются напрямую с сайта.

## 🏭 AI Software Factory

**AI Software Factory — вторая часть проекта:** скиллы, роли агентов и рабочие процессы, с помощью которых развивается AniStar TV.

Человек задаёт цель и принимает результат. Агенты исследуют код, готовят планы и задачи, реализуют изменения, пишут тесты и проводят ревью. В репозитории доступны инструкции этих процессов и инструменты локальных проверок.

Фабрику можно изучать отдельно от приложения: посмотреть, как разделены роли, устроена передача задач и проверяются результаты работы агентов. Начните с [руководства AI Software Factory](docs/07_ai_tooling.md).

## 🚀 Установка проекта

Для подготовки приложения используйте [AniStar Install](.agents/skills/anistar-install/SKILL.md).
Для встроенной фабрики подготовьте Python 3.14 и выполните `.factory/tooling/bin/cli setup` из корня репозитория. [Настройки и проверка](docs/07_ai_tooling.md).

**Вручную:** нужны Git, Bash, FVM, Python 3.10+, JDK 17 и настроенный Android SDK. Команды из корня проекта:

```bash
# Установка инструментов на macOS
brew install git bash fvm python@3.12
brew install --cask temurin@17
# brew install --cask android-studio  # (опционально) для настройки Android SDK
# brew install gh lefthook gitleaks osv-scanner semgrep ffmpeg  # (опционально)

fvm install
fvm flutter pub get --enforce-lockfile  # Устанавливает и Melos
fvm dart run melos bootstrap --enforce-lockfile
fvm dart run melos run generate
fvm dart run melos run env:prepare
fvm dart run melos run run:dev
```

Для Android подключите устройство или эмулятор. Для iPhone Simulator используйте macOS с Xcode и выберите dev/prod конфигурацию VS Code. `env:prepare` проверяет `env/dev.json` и создаёт отсутствующий `env/prod.json` из шаблона, не перезаписывая существующий файл. Подробности находятся в [Melos tooling](docs/melos_tooling.md). [Требования к окружению](.agents/skills/anistar-install/references/project-environment.md).

## 📚 Документация

- [Документация](docs/README.md) — карта руководств, контрактов, пакетов и инструментов.
- [История изменений](CHANGELOG.md) — изменения по выпускам.

## 📄 Лицензия

[Alexey Zdorovich (Overman775)](https://github.com/Overman775) распространяет код приложения и собственные материалы AI Software Factory по [Apache License 2.0](LICENSE). К ним относятся скиллы, описания ролей, контракты и скрипты. [Уведомление об авторских правах](NOTICE).

Сторонние компоненты и материалы сохраняют свои лицензии. См. [лицензии компонентов фабрики](.factory/licenses/), [иконок приложения](lib/packages/ui_kit/assets/icons/LICENSE) и [иконок прототипа](prototype/assets/lucide/LICENSE).
