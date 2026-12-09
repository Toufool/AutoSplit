from __future__ import annotations

import os
import sys
import tomllib
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, NoReturn, TypedDict, cast, override
from warnings import deprecated

import tomli_w
from PySide6 import QtCore, QtWidgets

import error_messages
from capture_method import (
    CaptureMethodEnum,
    Region,
    change_capture_method,
    get_available_capture_methods,
)
from hotkeys import HOTKEYS, CommandStr, is_valid_hotkey_name, remove_all_hotkeys, set_hotkey
from menu_bar import open_settings
from utils import auto_split_directory, is_network_path

if TYPE_CHECKING:
    from AutoSplit import AutoSplit

QT_SETTINGS = QtCore.QSettings("AutoSplit", "AutoSplit")


class UserProfileDict(TypedDict):
    split_hotkey: str
    reset_hotkey: str
    undo_split_hotkey: str
    skip_split_hotkey: str
    pause_hotkey: str
    screenshot_hotkey: str
    toggle_auto_reset_image_hotkey: str
    fps_limit: int
    live_capture_region: bool
    display_pause_timer: bool
    capture_method: str | CaptureMethodEnum
    capture_device_id: int
    capture_device_name: str
    default_comparison_method: int
    default_similarity_threshold: float
    default_delay_time: int
    default_pause_time: float
    loop_splits: bool
    start_also_resets: bool
    enable_auto_reset: bool
    split_image_directory: str
    screenshot_directory: str
    open_screenshot: bool
    screenshot_on: list[CommandStr]
    captured_window_title: str
    capture_region: Region

    @override
    @deprecated("Use `copy.deepcopy` instead")
    def copy(self) -> NoReturn:
        return super().copy()  # pyright: ignore[reportGeneralTypeIssues]


def get_default_profile() -> UserProfileDict:
    """
    A new profile with default settings.
    Not a constant, as the default capture method can only be known once the `QApplication` exists
    (see `get_available_capture_methods`).
    """
    return UserProfileDict(
        split_hotkey="",
        reset_hotkey="",
        undo_split_hotkey="",
        skip_split_hotkey="",
        pause_hotkey="",
        screenshot_hotkey="",
        toggle_auto_reset_image_hotkey="",
        fps_limit=60,
        live_capture_region=True,
        display_pause_timer=True,
        capture_method=get_available_capture_methods().get_method_by_index(0),
        capture_device_id=0,
        capture_device_name="",
        default_comparison_method=0,
        default_similarity_threshold=0.95,
        default_delay_time=0,
        default_pause_time=10,
        loop_splits=False,
        start_also_resets=False,
        enable_auto_reset=True,
        split_image_directory="",
        screenshot_directory="",
        open_screenshot=True,
        screenshot_on=[],
        captured_window_title="",
        capture_region=Region(x=0, y=0, width=1, height=1),
    )


def have_settings_changed(autosplit: AutoSplit):
    return autosplit.settings_dict != autosplit.last_saved_settings


def save_settings(autosplit: AutoSplit):
    """@return: The save settings filepath. Or None if "Save Settings As" is cancelled."""
    return (
        __save_settings_to_file(autosplit, autosplit.last_successfully_loaded_settings_file_path)
        if autosplit.last_successfully_loaded_settings_file_path
        else save_settings_as(autosplit)
    )


def save_settings_as(autosplit: AutoSplit):
    """@return: The save settings filepath selected. Empty if cancelled."""
    # User picks save destination
    save_settings_file_path = QtWidgets.QFileDialog.getSaveFileName(
        autosplit,
        "Save Settings As",
        autosplit.last_successfully_loaded_settings_file_path
        or os.path.join(auto_split_directory, "settings.toml"),
        "TOML (*.toml)",
    )[0]

    # If user cancels save destination window, don't save settings
    if not save_settings_file_path:
        return ""

    return __save_settings_to_file(autosplit, save_settings_file_path)


def __save_settings_to_file(autosplit: AutoSplit, save_settings_file_path: str):
    # Save settings to a .toml file
    with open(save_settings_file_path, "wb") as file:
        tomli_w.dump(autosplit.settings_dict, file)
    autosplit.last_saved_settings = deepcopy(autosplit.settings_dict)
    autosplit.last_successfully_loaded_settings_file_path = save_settings_file_path
    return save_settings_file_path


def __unset_network_directories(autosplit: AutoSplit, loaded_settings: UserProfileDict):
    """Accessing a network path can leak NTLM credentials. Don't trust those from a file."""
    network_directories: dict[str, str] = {}
    for setting in ("split_image_directory", "screenshot_directory"):
        directory = loaded_settings[setting]
        if is_network_path(directory):
            network_directories[setting] = directory
            loaded_settings[setting] = ""
    if network_directories:
        autosplit.show_error_signal.emit(
            partial(error_messages.invalid_settings_network_directories, network_directories)
        )


def __load_settings_from_file(autosplit: AutoSplit, load_settings_file_path: str):
    if load_settings_file_path.endswith(".pkl"):
        autosplit.show_error_signal.emit(error_messages.old_version_settings_file)
        return False

    # Allow seamlessly reloading the entire settings widget
    settings_widget_was_open = False
    settings_widget = cast("QtWidgets.QWidget | None", autosplit.SettingsWidget)
    if settings_widget:
        settings_widget_was_open = settings_widget.isVisible()
        settings_widget.close()

    try:  # noqa: PLW0717 # Generic "invalid settings". No need for granularity
        with open(load_settings_file_path, mode="rb") as file:
            # Casting here just so we can build an actual UserProfileDict once we're done validating
            # Fallback to default settings if some are missing from the file.
            # This happens when new settings are added.
            loaded_settings = get_default_profile() | cast("UserProfileDict", tomllib.load(file))

        # TODO: Data Validation / fallbacks ?
        loaded_settings["screenshot_on"] = list(set(loaded_settings["screenshot_on"]))
        if sys.platform == "win32":
            __unset_network_directories(autosplit, loaded_settings)
        autosplit.settings_dict = UserProfileDict(**loaded_settings)
        autosplit.last_saved_settings = deepcopy(autosplit.settings_dict)

        autosplit.x_spinbox.setValue(autosplit.settings_dict["capture_region"]["x"])
        autosplit.y_spinbox.setValue(autosplit.settings_dict["capture_region"]["y"])
        autosplit.width_spinbox.setValue(autosplit.settings_dict["capture_region"]["width"])
        autosplit.height_spinbox.setValue(autosplit.settings_dict["capture_region"]["height"])
        autosplit.split_image_folder_input.setText(autosplit.settings_dict["split_image_directory"])
    except FileNotFoundError, MemoryError, TypeError, tomllib.TOMLDecodeError:
        autosplit.show_error_signal.emit(error_messages.invalid_settings)
        return False

    remove_all_hotkeys()
    invalid_hotkeys: dict[str, object] = {}
    for hotkey in HOTKEYS:
        hotkey_name = f"{hotkey}_hotkey"
        hotkey_value = autosplit.settings_dict.get(hotkey_name)
        if not hotkey_value:
            continue
        # Hotkeys are sent as keystrokes. Never keep an invalid one around.
        if not is_valid_hotkey_name(hotkey_value):
            invalid_hotkeys[hotkey_name] = hotkey_value
            autosplit.settings_dict[hotkey_name] = ""  # pyright: ignore[reportGeneralTypeIssues]
            autosplit.last_saved_settings[hotkey_name] = ""  # pyright: ignore[reportGeneralTypeIssues]
            continue
        if not autosplit.is_auto_controlled:
            set_hotkey(autosplit, hotkey, hotkey_value)
    if invalid_hotkeys:
        autosplit.show_error_signal.emit(
            partial(error_messages.invalid_settings_hotkeys, invalid_hotkeys)
        )

    change_capture_method(
        cast("CaptureMethodEnum", autosplit.settings_dict["capture_method"]),
        autosplit,
    )
    if autosplit.settings_dict["capture_method"] != CaptureMethodEnum.VIDEO_CAPTURE_DEVICE:
        autosplit.capture_method.recover_window(autosplit.settings_dict["captured_window_title"])
    if not autosplit.capture_method.check_selected_region_exists():
        autosplit.live_image.setText(
            "Reload settings after opening"
            + f"\n{autosplit.settings_dict['captured_window_title']!r}"
            + "\nto automatically load Capture Region"
        )

    if settings_widget_was_open:
        open_settings(autosplit)

    return True


def load_settings(autosplit: AutoSplit, from_path: str = ""):
    load_settings_file_path = (
        from_path
        or QtWidgets.QFileDialog.getOpenFileName(
            autosplit,
            "Load Profile",
            os.path.join(auto_split_directory, "settings.toml"),
            "TOML (*.toml)",
        )[0]
    )
    if not (
        load_settings_file_path  # fmt: skip
        and __load_settings_from_file(autosplit, load_settings_file_path)
    ):
        return

    autosplit.last_successfully_loaded_settings_file_path = load_settings_file_path
    autosplit.reload_images_signal.emit()


def load_settings_on_open(autosplit: AutoSplit):
    settings_files = [
        file  # fmt: skip
        for file in os.listdir(auto_split_directory)
        if file.endswith(".toml")
    ]

    # Find all .tomls in AutoSplit folder, error if there is not exactly 1
    error = None
    if len(settings_files) < 1:
        error = error_messages.no_settings_file_on_open
    elif len(settings_files) > 1:
        error = error_messages.too_many_settings_files_on_open
    if error:
        change_capture_method(get_available_capture_methods().get_method_by_index(0), autosplit)
        error()
        return

    load_settings(autosplit, os.path.join(auto_split_directory, settings_files[0]))
