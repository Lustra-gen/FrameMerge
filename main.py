import json
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"


def now_str() -> str:
    return time.strftime("%H:%M:%S")


def format_seconds(seconds: float) -> str:
    total_seconds = max(seconds, 0.0)
    minutes, secs = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{secs:05.2f}"


def timestamp_for_filename(dt: datetime) -> str:
    return dt.strftime("%Y%m%d_%H%M%S")


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Не найден config.json: {CONFIG_PATH}")

    with CONFIG_PATH.open("r", encoding="utf-8") as file:
        config = json.load(file)

    if not isinstance(config, dict):
        raise ValueError("config.json должен содержать JSON-объект")

    return config


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def resolve_path_from_base(relative_or_absolute: str) -> Path:
    path = Path(relative_or_absolute)
    return path if path.is_absolute() else BASE_DIR / path


def log_message(config: dict[str, Any], message: str) -> None:
    line = f"[{now_str()}] {message}"
    print(line, flush=True)

    logging_cfg = config.get("logging", {})
    if logging_cfg.get("enabled", False):
        log_file = resolve_path_from_base(logging_cfg.get("log_file", "render_log.txt"))
        ensure_dir(log_file.parent)
        with log_file.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


def write_json_report(
    config: dict[str, Any],
    started_at: datetime,
    finished_at: datetime,
    success_count: int,
    error_count: int,
    entries: list[dict[str, Any]],
) -> Path:
    output_dir = resolve_path_from_base(config.get("output_dir", "output"))
    ensure_dir(output_dir)

    report_path = output_dir / f"render_report_{timestamp_for_filename(finished_at)}.json"
    report_payload = {
        "report_created_at": finished_at.isoformat(timespec="seconds"),
        "run_started_at": started_at.isoformat(timespec="seconds"),
        "run_finished_at": finished_at.isoformat(timespec="seconds"),
        "total_cases": len(entries),
        "success_count": success_count,
        "error_count": error_count,
        "entries": entries,
    }

    with report_path.open("w", encoding="utf-8") as file:
        json.dump(report_payload, file, ensure_ascii=False, indent=2)

    return report_path


def normalize_name(name: str) -> str:
    normalized = name.lower().strip()
    normalized = normalized.replace("_", " ").replace("-", " ")
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def list_files(folder: Path) -> list[str]:
    return sorted(file.name for file in folder.iterdir() if file.is_file())


def run_quiet_cmd(command: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Команда не найдена: {command[0]}") from exc

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        details = stderr or stdout or "без текста ошибки"
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {details}")

    return result


def run_ffmpeg(command: Sequence[str]) -> None:
    result = run_quiet_cmd(command)
    if result.stderr.strip():
        # При -loglevel error сюда попадут только ошибки, но код возврата уже проверен выше.
        pass


def extract_last_frame_from_video(video_path: Path, output_image_path: Path) -> None:
    seek_offsets_seconds = [0.001, 0.05, 0.2, 1.0]
    ensure_dir(output_image_path.parent)

    for offset in seek_offsets_seconds:
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-sseof",
            f"-{offset:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(output_image_path),
        ]
        try:
            run_quiet_cmd(command)
        except RuntimeError:
            continue

        if output_image_path.exists() and output_image_path.stat().st_size > 0:
            return

    raise RuntimeError(f"Не удалось извлечь последний кадр из видео: {video_path}")


def extract_first_frame_from_video(video_path: Path, output_image_path: Path) -> None:
    ensure_dir(output_image_path.parent)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        str(output_image_path),
    ]
    run_quiet_cmd(command)

    if not output_image_path.exists() or output_image_path.stat().st_size <= 0:
        raise RuntimeError(f"Не удалось извлечь первый кадр из видео: {video_path}")


def probe_media_dimensions(file_path: Path) -> tuple[int, int]:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        str(file_path),
    ]
    result = run_quiet_cmd(command)
    raw = result.stdout.strip()

    if "x" not in raw:
        raise RuntimeError(f"Не удалось получить размеры media: {file_path}")

    width_str, height_str = raw.split("x", 1)
    width = int(width_str)
    height = int(height_str)

    if width <= 0 or height <= 0:
        raise RuntimeError(f"Некорректные размеры media: {file_path} -> {width}x{height}")

    return width, height


def probe_video_duration(video_path: Path) -> float:
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    result = run_quiet_cmd(command)
    raw = result.stdout.strip()

    duration: float | None = None
    if raw and raw.upper() != "N/A":
        duration = float(raw)

    if duration is None or duration <= 0:
        fallback_command = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
        fallback_result = run_quiet_cmd(fallback_command)
        fallback_raw = fallback_result.stdout.strip()
        if not fallback_raw or fallback_raw.upper() == "N/A":
            raise RuntimeError(f"Не удалось определить длительность видео: {video_path}")
        duration = float(fallback_raw)

    if duration <= 0:
        raise RuntimeError(f"Длительность видео должна быть больше 0: {video_path}")

    return duration


def list_music_files(
    music_dir: Path,
    allowed_extensions: Sequence[str],
    recursive: bool,
    ignored_directories: Sequence[str],
) -> list[Path]:
    if not music_dir.exists():
        raise FileNotFoundError(f"Папка с музыкой не найдена: {music_dir}")
    if not music_dir.is_dir():
        raise NotADirectoryError(f"Путь с музыкой не является папкой: {music_dir}")

    ignored = {name.strip().lower() for name in ignored_directories if name.strip()}

    if not recursive:
        music_files = list_allowed_files(music_dir, allowed_extensions)
    else:
        music_files = []
        for file in music_dir.rglob("*"):
            if not file.is_file() or not is_allowed_extension(file, allowed_extensions):
                continue

            relative_parts = [part.lower() for part in file.relative_to(music_dir).parts[:-1]]
            if any(part in ignored for part in relative_parts):
                continue

            music_files.append(file)

        music_files.sort(key=lambda file: str(file.relative_to(music_dir)).lower())

    if not music_files:
        if recursive:
            ignored_text = ", ".join(sorted(ignored)) if ignored else "нет"
            raise FileNotFoundError(
                "В папке с музыкой нет подходящих файлов с учетом фильтрации "
                f"(recursive={recursive}, ignored_directories={ignored_text}): {music_dir}"
            )
        raise FileNotFoundError(f"В папке с музыкой нет подходящих файлов: {music_dir}")

    return music_files


def build_music_pool(config: dict[str, Any]) -> list[Path]:
    music_cfg = config.get("music", {})
    if not music_cfg.get("enabled", False):
        return []

    music_dir = resolve_path_from_base(music_cfg.get("directory", "assets/music"))
    music_extensions = music_cfg.get(
        "extensions",
        [".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"],
    )
    music_recursive = bool(music_cfg.get("recursive", True))
    ignored_directories_raw = music_cfg.get("ignored_directories", ["ignore"])
    ignored_directories = (
        [str(item) for item in ignored_directories_raw]
        if isinstance(ignored_directories_raw, Sequence) and not isinstance(ignored_directories_raw, str)
        else ["ignore"]
    )

    music_files = list_music_files(
        music_dir=music_dir,
        allowed_extensions=music_extensions,
        recursive=music_recursive,
        ignored_directories=ignored_directories,
    )
    random.shuffle(music_files)
    return music_files


def choose_music_track_for_folder(music_pool: list[Path], used_music_tracks: set[Path]) -> Path | None:
    if not music_pool:
        return None

    for track in music_pool:
        if track not in used_music_tracks:
            used_music_tracks.add(track)
            return track

    return None


def get_aspect_ratio(file_path: Path) -> float:
    width, height = probe_media_dimensions(file_path)
    return width / height


def detect_layout_from_ratio(ratio: float, config: dict[str, Any]) -> str | None:
    aspect_rules = config.get("aspect_ratio_detection", {})
    for layout_name, rule in aspect_rules.items():
        min_ratio = float(rule["min_ratio"])
        max_ratio = float(rule["max_ratio"])
        if min_ratio <= ratio <= max_ratio:
            return layout_name
    return None


def detect_layout(
    first_path: Path,
    last_path: Path,
    video_path: Path,
    config: dict[str, Any],
) -> str:
    layouts = config.get("layouts", {})
    layout_mode = str(config.get("layout_mode", "manual")).lower()
    active_layout = config.get("active_layout")
    fallback_layout = config.get("fallback_layout")

    if layout_mode == "manual":
        if active_layout not in layouts:
            raise ValueError(f"active_layout '{active_layout}' отсутствует в config['layouts']")
        return str(active_layout)

    if layout_mode != "auto":
        raise ValueError(f"Неизвестный layout_mode: {layout_mode}")

    if fallback_layout not in layouts:
        raise ValueError(f"fallback_layout '{fallback_layout}' отсутствует в config['layouts']")

    first_layout = detect_layout_from_ratio(get_aspect_ratio(first_path), config)
    last_layout = detect_layout_from_ratio(get_aspect_ratio(last_path), config)
    video_layout = detect_layout_from_ratio(get_aspect_ratio(video_path), config)

    if first_layout and first_layout == last_layout == video_layout:
        return first_layout
    if video_layout:
        return video_layout
    if first_layout and first_layout == last_layout:
        return first_layout
    return str(fallback_layout)


def build_fit_filter(input_label: str, slot: dict[str, Any], fit_mode: str, output_label: str) -> str:
    width = int(slot["w"])
    height = int(slot["h"])

    if fit_mode == "cover":
        return (
            f"{input_label}"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}[{output_label}]"
        )

    if fit_mode == "contain":
        return (
            f"{input_label}"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black[{output_label}]"
        )

    if fit_mode == "stretch":
        return f"{input_label}scale={width}:{height}[{output_label}]"

    raise ValueError(f"Неизвестный fit_mode: {fit_mode}")


def build_ffmpeg_command(
    template_path: Path,
    first_path: Path,
    last_path: Path,
    video_path: Path,
    output_path: Path,
    layout_cfg: dict[str, Any],
    render_cfg: dict[str, Any],
    fps: int,
    duration: float,
    music_path: Path | None,
) -> list[str]:
    slots = layout_cfg["slots"]
    fit_mode = str(layout_cfg.get("fit_mode", "cover")).lower()
    pixel_format = render_cfg.get("pixel_format", "yuv420p")
    overwrite = bool(render_cfg.get("overwrite", True))
    copy_audio_if_present = bool(render_cfg.get("copy_audio_if_present", True))
    template_width, template_height = probe_media_dimensions(template_path)

    first_slot = slots["first"]
    last_slot = slots["last"]
    video_slot = slots["video"]

    filter_parts = [
        f"[0:v]scale={template_width}:{template_height}[template]",
        build_fit_filter("[1:v]", first_slot, fit_mode, "first"),
        build_fit_filter("[2:v]", last_slot, fit_mode, "last"),
        "[3:v]split=2[video_timeline][video_slot_src]",
        (
            f"[video_timeline]scale={template_width}:{template_height},"
            f"setsar=1,format=rgba,colorchannelmixer=aa=0[canvas]"
        ),
        build_fit_filter("[video_slot_src]", video_slot, fit_mode, "video"),
        (
            "[canvas][template]overlay=0:0[bg0]"
        ),
        (
            f"[bg0][first]overlay={int(first_slot['x'])}:{int(first_slot['y'])}[bg1]"
        ),
        (
            f"[bg1][last]overlay={int(last_slot['x'])}:{int(last_slot['y'])}[bg2]"
        ),
        (
            f"[bg2][video]overlay={int(video_slot['x'])}:{int(video_slot['y'])},"
            f"format={pixel_format}[vout]"
        ),
    ]
    filter_complex = ";".join(filter_parts)

    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y" if overwrite else "-n",
        "-framerate",
        str(fps),
        "-loop",
        "1",
        "-i",
        str(template_path),
        "-framerate",
        str(fps),
        "-loop",
        "1",
        "-i",
        str(first_path),
        "-framerate",
        str(fps),
        "-loop",
        "1",
        "-i",
        str(last_path),
        "-i",
        str(video_path),
    ]

    if music_path is not None:
        command.extend(["-i", str(music_path)])

    command.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
        ]
    )

    if music_path is not None:
        command.extend(
            [
                "-map",
                "4:a:0",
                "-c:a",
                str(render_cfg.get("audio_codec", "aac")),
            ]
        )
    elif copy_audio_if_present:
        command.extend(
            [
                "-map",
                "3:a?",
                "-c:a",
                str(render_cfg.get("audio_codec", "aac")),
            ]
        )
    else:
        command.append("-an")

    command.extend(
        [
            "-c:v",
            str(render_cfg.get("video_codec", "libx264")),
            "-pix_fmt",
            str(pixel_format),
            "-t",
            f"{duration:.6f}",
            str(output_path),
        ]
    )

    return command


def is_allowed_extension(file_path: Path, allowed_extensions: Sequence[str]) -> bool:
    allowed = {extension.lower() for extension in allowed_extensions}
    return file_path.suffix.lower() in allowed


def list_allowed_files(folder: Path, allowed_extensions: Sequence[str]) -> list[Path]:
    return sorted(
        (
            file
            for file in folder.iterdir()
            if file.is_file() and is_allowed_extension(file, allowed_extensions)
        ),
        key=lambda file: file.name.lower(),
    )


def extract_numeric_stem_value(file_path: Path) -> int | None:
    stem = file_path.stem.strip()
    if re.fullmatch(r"\d+", stem) is None:
        return None
    return int(stem)


def find_asset_by_numeric_parity(
    files: Sequence[Path],
    parity: str,
    excluded_files: Sequence[Path] = (),
) -> Path | None:
    normalized_parity = parity.lower().strip()
    if normalized_parity not in {"odd", "even"}:
        raise ValueError(f"Неизвестная parity для numeric_frame_detection: {parity}")

    excluded = {file.resolve() for file in excluded_files}
    matched_files: list[tuple[int, Path]] = []

    for file in files:
        if file.resolve() in excluded:
            continue
        numeric_value = extract_numeric_stem_value(file)
        if numeric_value is None:
            continue
        if normalized_parity == "odd" and numeric_value % 2 == 1:
            matched_files.append((numeric_value, file))
        if normalized_parity == "even" and numeric_value % 2 == 0:
            matched_files.append((numeric_value, file))

    if not matched_files:
        return None

    matched_files.sort(key=lambda item: (item[0], item[1].name.lower()))
    return matched_files[0][1]


def find_named_asset(
    folder: Path,
    allowed_extensions: Sequence[str],
    candidate_names: Sequence[str],
    naming_mode: str,
) -> Path | None:
    files = list_allowed_files(folder, allowed_extensions)
    normalized_candidates = [normalize_name(name) for name in candidate_names]

    for file in files:
        if normalize_name(file.stem) in normalized_candidates:
            return file

    if naming_mode in {"contains", "exact_or_contains"}:
        for file in files:
            normalized_stem = normalize_name(file.stem)
            for candidate in normalized_candidates:
                if candidate in normalized_stem:
                    return file

    if naming_mode not in {"exact", "contains", "exact_or_contains"}:
        raise ValueError(f"Неизвестный naming_mode: {naming_mode}")

    return None


def find_assets(folder: Path, config: dict[str, Any]) -> tuple[Path | None, Path | None, Path]:
    naming = config.get("naming", {})
    naming_mode = str(config.get("naming_mode", "exact_or_contains")).lower()
    image_extensions = config.get("image_extensions", [])
    video_extensions = config.get("video_extensions", [])
    numeric_detection = config.get("numeric_frame_detection", {})

    first_path = find_named_asset(
        folder,
        image_extensions,
        naming.get("first_frame_names", []),
        naming_mode,
    )
    last_path = find_named_asset(
        folder,
        image_extensions,
        naming.get("last_frame_names", []),
        naming_mode,
    )
    video_path = find_named_asset(
        folder,
        video_extensions,
        naming.get("video_names", []),
        naming_mode,
    )

    image_files = list_allowed_files(folder, image_extensions)
    video_files = list_allowed_files(folder, video_extensions)

    if numeric_detection.get("enabled", False):
        if first_path is None:
            first_path = find_asset_by_numeric_parity(
                image_files,
                str(numeric_detection.get("first_frame_parity", "odd")),
            )
        if last_path is None:
            last_path = find_asset_by_numeric_parity(
                image_files,
                str(numeric_detection.get("last_frame_parity", "even")),
                excluded_files=[first_path] if first_path is not None else (),
            )

    if first_path is None and len(image_files) == 2:
        first_path = image_files[0]
    if last_path is None and len(image_files) == 2:
        remaining_images = [file for file in image_files if file != first_path]
        if len(remaining_images) == 1:
            last_path = remaining_images[0]
    if video_path is None and len(video_files) == 1:
        video_path = video_files[0]

    files_snapshot = ", ".join(list_files(folder)) or "нет файлов"

    if video_path is None:
        raise FileNotFoundError(f"Не найден video в '{folder.name}'. Файлы: {files_snapshot}")

    return first_path, last_path, video_path


def process_folder(
    folder: Path,
    config: dict[str, Any],
    index: int,
    total: int,
    music_pool: list[Path],
    used_music_tracks: set[Path],
) -> dict[str, Any]:
    started_at = time.time()

    log_message(config, f"[{index}/{total}] Обработка: {folder.name}")
    first_path, last_path, video_path = find_assets(folder, config)

    with tempfile.TemporaryDirectory(prefix="framemerge_") as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        extracted_first_from_video = False
        extracted_last_from_video = False

        if first_path is None:
            extracted_first_path = temp_dir / f"{video_path.stem}_first_frame.png"
            extract_first_frame_from_video(video_path, extracted_first_path)
            first_path = extracted_first_path
            extracted_first_from_video = True

        if last_path is None:
            extracted_last_path = temp_dir / f"{video_path.stem}_last_frame.png"
            extract_last_frame_from_video(video_path, extracted_last_path)
            last_path = extracted_last_path
            extracted_last_from_video = True

        if extracted_first_from_video and extracted_last_from_video:
            log_message(config, "  First и last не найдены как изображения, использованы кадры из video")
        elif extracted_first_from_video:
            log_message(config, "  First frame не найден как изображение, использован первый кадр из video")
        elif extracted_last_from_video:
            log_message(config, "  Last frame не найден как изображение, использован последний кадр из video")

        log_message(config, f"  Найдены файлы: first={first_path.name}, last={last_path.name}, video={video_path.name}")

        selected_layout = detect_layout(first_path, last_path, video_path, config)
        layouts = config.get("layouts", {})
        if selected_layout not in layouts:
            raise ValueError(f"layout '{selected_layout}' отсутствует в config['layouts']")

        layout_cfg = layouts[selected_layout]
        template_path = resolve_path_from_base(layout_cfg["template_path"])
        if not template_path.exists():
            raise FileNotFoundError(f"Не найден template_path: {template_path}")

        duration = probe_video_duration(video_path)
        log_message(config, f"  Layout: {selected_layout}")
        log_message(config, f"  Длительность input video: {duration:.3f} сек")

        music_path = choose_music_track_for_folder(music_pool, used_music_tracks)
        if music_path is not None:
            log_message(config, f"  Музыка: {music_path.name}")

        output_dir = resolve_path_from_base(config.get("output_dir", "output"))
        ensure_dir(output_dir)

        output_suffix = str(config.get("output_suffix", "_redy"))
        output_name = f"{folder.name}_{video_path.stem}{output_suffix}.mp4"
        output_path = output_dir / output_name

        fps = int(config.get("fps", 30))
        render_cfg = config.get("render", {})

        command = build_ffmpeg_command(
            template_path=template_path,
            first_path=first_path,
            last_path=last_path,
            video_path=video_path,
            output_path=output_path,
            layout_cfg=layout_cfg,
            render_cfg=render_cfg,
            fps=fps,
            duration=duration,
            music_path=music_path,
        )

        log_message(config, f"  Output: {output_path.name}")
        log_message(config, "  Рендер начат")
        run_ffmpeg(command)
        elapsed = time.time() - started_at
        log_message(config, f"  Рендер завершен за {format_seconds(elapsed)}")

        return {
            "folder_name": folder.name,
            "status": "success",
            "layout": selected_layout,
            "input_video": video_path.name,
            "output_video": output_path.name,
            "duration_seconds": round(duration, 6),
            "music_file": music_path.name if music_path is not None else None,
            "music_path": str(music_path) if music_path is not None else None,
            "processed_at": datetime.now().isoformat(timespec="seconds"),
        }


def main() -> None:
    started_at = time.time()
    started_dt = datetime.now()
    config = load_config()

    input_dir = resolve_path_from_base(config.get("input_dir", "input"))
    output_dir = resolve_path_from_base(config.get("output_dir", "output"))

    if not input_dir.exists():
        raise FileNotFoundError(f"Папка input не найдена: {input_dir}")

    ensure_dir(output_dir)

    music_cfg = config.get("music", {})
    music_dir = resolve_path_from_base(music_cfg.get("directory", "assets/music"))
    music_pool = build_music_pool(config)
    used_music_tracks: set[Path] = set()
    folders = sorted(
        (
            path
            for path in input_dir.iterdir()
            if path.is_dir() and path.resolve() != music_dir.resolve()
        ),
        key=lambda path: path.name.lower(),
    )

    if music_cfg.get("enabled", False) and len(music_pool) < len(folders):
        raise ValueError(
            "Недостаточно музыкальных файлов для уникального выбора без повторов "
            "после фильтрации music.recursive/music.ignored_directories: "
            f"треков={len(music_pool)}, папок={len(folders)}"
        )

    log_message(config, f"Найдено папок: {len(folders)}")

    if not folders:
        log_message(config, "Подпапки для обработки не найдены")
        finished_dt = datetime.now()
        report_path = write_json_report(config, started_dt, finished_dt, 0, 0, [])
        log_message(config, f"JSON отчет: {report_path.name}")
        return

    success_count = 0
    error_count = 0
    report_entries: list[dict[str, Any]] = []

    for index, folder in enumerate(folders, start=1):
        try:
            entry = process_folder(folder, config, index, len(folders), music_pool, used_music_tracks)
            report_entries.append(entry)
            success_count += 1
        except KeyboardInterrupt:
            log_message(config, "Остановлено вручную")
            raise
        except Exception as exc:
            error_count += 1
            log_message(config, f"  Ошибка: {exc}")
            report_entries.append(
                {
                    "folder_name": folder.name,
                    "status": "error",
                    "error": str(exc),
                    "processed_at": datetime.now().isoformat(timespec="seconds"),
                }
            )

    total_elapsed = time.time() - started_at
    log_message(config, f"Успешно: {success_count}")
    log_message(config, f"С ошибкой: {error_count}")
    log_message(config, f"Общее время: {format_seconds(total_elapsed)}")
    finished_dt = datetime.now()
    report_path = write_json_report(config, started_dt, finished_dt, success_count, error_count, report_entries)
    log_message(config, f"JSON отчет: {report_path.name}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"[{now_str()}] Скрипт остановлен вручную", flush=True)
        sys.exit(1)
    except Exception as exc:
        print(f"[{now_str()}] Критическая ошибка: {exc}", flush=True)
        sys.exit(1)
