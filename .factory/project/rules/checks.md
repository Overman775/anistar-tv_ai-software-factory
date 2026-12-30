# AniStar project checks

Use `docs/melos_tooling.md` and `docs/05_development_and_testing.md` for
commands, selector syntax and coverage. The coordinator selects applicable
checks. The engine runs registered commands in Verify. Serialize shared
Flutter, Gradle and generator resources. Implementer owns changes and tests
and hands off affected paths and test names. Judge reads the receipts and
requests additional verification through the coordinator.

For a slice, select the regression and existing tests covering affected
consumers. Use a supported test path or name. Record the actual selection and
completed count. For example, a change to shared catalog/favorites state also
needs the navigation, tab switching and pull-to-refresh widget tests. A widget
test does not establish native IME behavior, and fixture results do not establish
live behavior. Live tests require their authorized scope.

For applicable application changes, run the registered Melos commands once
in the final Verify step after all writers finish on the integrated tree:

1. `fvm dart run melos run check`
2. `fvm dart run melos run test:e2e`
3. `fvm dart run melos run build:android:prod:apk`

The full `check` includes format checking, analyzer, DCM and tests. Schedule
standalone workspace-wide `analyze`, `dcm`, `format:check` when Dart/Flutter
changes require these checks outside that aggregate, or when an earlier check
is explicitly required. Package `--scope` does not narrow these three commands.
Record why each project gate applies. Focused results do not discharge a full
gate. Diagnose a failure with the smallest relevant scenario and obtain fresh
receipts for the corrected candidate.

Владелец AniStar TV разрешил обновлять затронутые golden-эталоны, если изменение
соответствует ожидаемому результату задачи. Сравнение в Verify создаёт
диагностические PNG. Implementer проверяет наблюдаемое поведение,
diff и точные пути и применяет разрешённое изображение в своей области записи.
Затем координатор назначает повторное сравнение в Verify.
Для полупрозрачного элемента проверить
видимость контура и фона на стабильном изображении во всех затронутых профилях
TV и mobile. Увеличение задержек и числа нажатий требует установленной причины.

Если для единственного расхождения `anistar-check` требуется расширить область
на новые эталоны, оформите блокировку `APPROVAL_REQUIRED` по
[процедуре согласования](../../workflow/README.md#continue-after-an-external-approval).
Укажите действие `update-golden-baselines`, квитанцию неудачной проверки,
точные пути и SHA-256 просмотренных кандидатов.
Координатор после согласования применяет одобренные PNG, вызывает
`resume-approved` и назначает новую проверку и требуемое ревью. Ошибка приложения
или теста возвращается Implementer.
