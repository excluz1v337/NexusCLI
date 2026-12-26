# NexusCLI — быстрый старт на Windows и публикация

## Как запустить

1. Распакуйте архив в отдельную папку, например на диске D:.
2. Установите 64-битный Python версии 3.12 или новее с python.org, если его нет.
   На Windows стандартная установка рассчитана на x86-64; ARM64 и 32-битная
   Windows пока не входят в поддерживаемые конфигурации sqlite-vec.
   Проверьте версию в PowerShell: `python --version` или `py -3.12 --version`
   (если установлен Python Launcher; для 3.13+ укажите свою версию).
3. Откройте PowerShell в папке проекта (там, где `pyproject.toml`).
   Если установлен uv, самый простой вариант:
   ```powershell
   uv tool install .
   nexuscli doctor
   nexuscli dashboard
   ```
   Если команда `nexuscli` не находится, выполните `uv tool update-shell`
   и откройте новый PowerShell. Нажмите Q, чтобы закрыть интерфейс и вернуться
   к командам.

   Если установлен pipx, вместо uv можно использовать `pipx install .`, затем
   при необходимости `pipx ensurepath` и новый PowerShell. Если нет uv или
   pipx, используйте обычное виртуальное окружение:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install .
   .\.venv\Scripts\nexuscli.exe doctor
   .\.venv\Scripts\nexuscli.exe dashboard
   ```
4. Попробуйте локальный поиск сразу: в папке NexusCLI уже есть документация,
   которую можно безопасно проиндексировать без API-ключа:
   ```powershell
   nexuscli --provider offline --db ./nexuscli-demo.sqlite3 index ./docs
   nexuscli --provider offline --db ./nexuscli-demo.sqlite3 search "reciprocal rank fusion" --root ./docs --limit 3
   ```
   Если использовали venv, замените `nexuscli` на `.\.venv\Scripts\nexuscli.exe`.
   Получите фрагменты с путями к исходным файлам; база демо не попадёт в Git.
5. Для хранения индекса на другом диске можно задать путь в текущем PowerShell:
   ```powershell
   $env:NEXUS_HOME = "D:\NexusCLI-data"
   nexuscli index "D:\MyProject"
   nexuscli search "retry" --root "D:\MyProject"
   ```
   Укажите существующий проект и доступный диск. При установке через venv
   замените `nexuscli` на `.\.venv\Scripts\nexuscli.exe`.

Без Ollama и внешних API доступны текстовый поиск, локальный Git-анализ,
системный TUI и настроенные расширения. Для генерации ответов установите Ollama,
загрузите выбранные модели и используйте команды из английского README. Перед
передачей исходников внешним API необходимо явно указать `--allow-remote`.
Установка зависимостей в чистом окружении требует интернета; обычная работа
локальных функций после установки не требует внешнего AI-сервиса.

## Публикация

Файл `SOURCE-SHA256SUMS.txt` содержит контрольные суммы всех остальных
файлов архива. Он и готовые пакеты из `dist/` не попадут в репозиторий:
CI соберёт новые пакеты при выпуске релиза.

Перед изменением исходников можно одним блоком проверить все файлы в
PowerShell из корневой папки распакованного архива:

```powershell
Get-Content .\SOURCE-SHA256SUMS.txt | ForEach-Object {
    $expected, $path = $_ -split '  ', 2
    if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $expected) {
        throw "Checksum mismatch: $path"
    }
}
"Checksums OK"
```

Контрольные суммы выявляют повреждение файлов, но не являются цифровой
подписью автора.

Создайте пустой репозиторий NexusCLI на GitHub, выберите Public, если готовы
открыть исходники. В папке распакованного проекта:

```powershell
git init -b main
git add .
git status --short
git commit -m "feat: initial NexusCLI release"
git remote add origin https://github.com/YOUR_USERNAME/NexusCLI.git
git push -u origin main
```

Замените YOUR_USERNAME на свой логин. После прохождения GitHub Actions:

```powershell
git tag -a v0.1.0 -m "NexusCLI 0.1.0"
git push origin v0.1.0
```

Рабочий процесс создаст GitHub Release с пакетами, но не публикует их на PyPI.
Архив не содержит ключей API, локальных индексов или личных данных.
Полная инструкция и список фич для анонса — в [PUBLISHING.md](PUBLISHING.md).

## Проверка

На этапе подготовки проверяется Linux/Python 3.12, 3.13 и 3.14, локальные интеграции и
headless TUI. Windows/macOS матрицу следует запустить на GitHub прежде, чем
заявлять о проверенной совместимости. Не выдавайте эвристический ревьюер
за сертифицированный анализатор безопасности.
