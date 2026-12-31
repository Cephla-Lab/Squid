# tests/control/test_theme_roles.py
import pytest
from qtpy.QtCore import QEvent, Qt
from qtpy.QtGui import QColor, QPalette
from qtpy.QtWidgets import QApplication, QFrame, QLabel, QPushButton, QWidget

import control.theme as theme

# Classic's light fills pin dark text in every state: on a dark OS colour scheme the palette text is white.
LAVENDER = "* { background-color: #C2C2FF; color: #000000; } *:disabled { color: #5c5c5c; }"
LIGHT_GREEN = "* { background-color: #C2FFC2; color: #000000; } *:disabled { color: #5c5c5c; }"


def test_classic_literals_are_pinned():
    s = theme.CLASSIC_STYLES
    assert s["primary"] == LAVENDER
    assert s["action"] == LAVENDER
    assert s["action:on"] == LIGHT_GREEN
    assert s["action-bold"] == (
        "* { background-color: #C2C2FF; color: #000000; font-weight: bold; } *:disabled { color: #5c5c5c; }"
    )
    assert s["note"] == "color: #666;"
    assert s["note-gray"] == "color: gray;"
    assert s["note-engine"] == "color: #707b7c;"
    assert s["hint"] == "color: #666; font-style: italic;"
    assert s["hint-gray"] == "color: gray; font-style: italic;"
    assert s["danger"] == "color: #CC0000; font-weight: bold;"
    assert s["danger-soft"] == "color: #e74c3c; font-weight: bold;"
    assert s["danger-text"] == "color: #c0392b;"
    assert s["danger-text-bold"] == "color: #c0392b; font-weight: bold;"
    assert s["alert"] == "color: #b00020;"
    assert s["alert-bold"] == "color: #b00020; font-weight: bold;"
    assert s["alert-bold-first"] == "font-weight: bold; color: #b00020;"
    assert s["alert-group"] == "QGroupBox { color: #b00020; }"
    assert s["success"] == "color: #2e7d32;"
    assert s["status-ok"] == "color: green;"
    assert s["status-bad"] == "color: red;"
    assert s["status-idle"] == "color: gray;"
    assert s["status-neutral"] == "color: palette(window-text);"
    assert s["status-info"] == "color: palette(link);"
    assert s["status-warn"] == "color: #a85400;"
    assert s["mono-note"] == "font-family: monospace; color: gray;"
    assert s["alert-badge"] == (
        "background-color: #FFB0B0; color: #000000; border: 1px solid #A00; padding: 2px 6px; font-weight: bold;"
    )
    assert s["banner-danger"] == "background-color: #FF6B6B; color: white; font-weight: bold; padding: 8px;"
    assert s["banner-engine"] == "background-color: #c0392b; color: white; padding: 4px;"
    assert s["callout-warning"] == "background-color: #fff3cd; color: #000000; padding: 10px; border-radius: 4px;"
    assert s["card"] == ""
    assert s["group-plain"] == ""
    assert s["drop-target"] == " {cls} {{ border: 3px dashed #4a90d9; }}"


def test_set_role_in_classic_applies_the_literal(qapp):
    theme.install(qapp, "classic")
    b = QPushButton()
    theme.set_role(b, "action", on=True)
    assert b.styleSheet() == LIGHT_GREEN
    theme.set_role(b, "action")
    assert b.styleSheet() == LAVENDER
    theme.set_role(b, "primary")
    assert b.styleSheet() == LAVENDER


def test_set_role_in_dark_sets_properties_not_literals(qapp):
    m = theme.install(qapp, "dark")
    try:
        b = QPushButton()
        theme.set_role(b, "action", on=True)
        assert b.styleSheet() == "" and b.property("role") == "action" and b.property("on") is True
        label = QLabel()
        theme.set_role(label, "hint")
        assert label.property("role") == "hint"
    finally:
        m.apply("classic")


def test_set_role_follows_a_switch_made_before_the_widget_existed(qapp):
    m = theme.install(qapp, "classic")
    try:
        m.apply("dark")
        b = QPushButton()
        theme.set_role(b, "primary")
        assert b.property("role") == "primary" and b.styleSheet() == ""
        m.apply("classic")
        theme.set_role(b, "primary")
        assert b.styleSheet() == LAVENDER
    finally:
        m.apply("classic")


def test_unknown_role_raises():
    with pytest.raises(KeyError):
        theme.classic_style("sparkly")


def test_card_sets_styled_background_only_in_skinned_themes(qapp):
    m = theme.install(qapp, "classic")
    try:
        w = QWidget()
        theme.set_role(w, "card")
        assert w.styleSheet() == "" and not w.testAttribute(Qt.WA_StyledBackground)
        m.apply("dark")
        theme.set_role(w, "card")
        assert w.property("role") == "card" and w.testAttribute(Qt.WA_StyledBackground)
    finally:
        m.apply("classic")


def test_drop_target_property_coexists_with_role(qapp):
    m = theme.install(qapp, "dark")
    try:
        b = QPushButton()
        theme.set_role(b, "action")
        b.setProperty("dropTarget", True)
        theme.set_role(b, "action", on=True)
        assert b.property("dropTarget") is True and b.property("role") == "action"
    finally:
        m.apply("classic")


def test_borders_are_one_device_pixel_at_any_scale():
    qss = theme.build_stylesheet(theme.LIGHT, 1.5, None)
    assert "border: 1px" in qss and "border: 2px" not in qss


def test_group_plain_has_no_title_band():
    qss = theme.build_stylesheet(theme.LIGHT, 1.0, None)
    assert 'QGroupBox[role="group-plain"] { margin-top: 0; }' in qss


def test_dark_palette_bevels_are_darker_than_button():
    p = theme.build_palette(theme.DARK)
    button = p.color(QPalette.Button).lightness()
    assert p.color(QPalette.Dark).lightness() < button
    assert p.color(QPalette.Mid).lightness() < button
    assert button < p.color(QPalette.Midlight).lightness() <= p.color(QPalette.Light).lightness()


def test_button_state_rules_exist():
    qss = theme.build_stylesheet(theme.LIGHT, 1.0, None)
    for rule in (
        'QPushButton[role="primary"]:hover',
        'QPushButton[role="primary"]:pressed',
        'QPushButton[role="action"][on="true"]:disabled',
        'QPushButton[role="primary"]:checked',
    ):
        assert rule in qss


def test_set_role_switches_off_a_state_left_out_of_a_later_call(qapp):
    m = theme.install(qapp, "dark")
    try:
        b = QPushButton()
        theme.set_role(b, "action", on=True)
        theme.set_role(b, "action")
        assert b.property("on") is False
    finally:
        m.apply("classic")


def test_every_classic_role_has_a_skinned_rule():
    qss = theme.build_stylesheet(theme.DARK, 1.0, None)
    for key in theme.CLASSIC_STYLES:
        if key == "drop-target":  # a format template for *[dropTarget="true"], not a role
            continue
        name, _, state = key.partition(":")
        selector = f'[role="{name}"]' + (f'[{state}="true"]' if state else "")
        assert selector in qss, key


def test_drop_target_feedback_classic_restores_original_sheet(qapp):
    theme.install(qapp, "classic")
    w = QWidget()
    w.setStyleSheet("color: red;")
    theme.set_drop_target_feedback(w, True)
    assert w.styleSheet() == "color: red; QWidget { border: 3px dashed #4a90d9; }"
    theme.set_drop_target_feedback(w, False)
    assert w.styleSheet() == "color: red;"


def test_drop_target_feedback_dark_sets_property(qapp):
    m = theme.install(qapp, "dark")
    try:
        w = QWidget()
        theme.set_drop_target_feedback(w, True)
        assert w.property("dropTarget") is True and w.styleSheet() == ""
        theme.set_drop_target_feedback(w, False)
        assert w.property("dropTarget") is False
    finally:
        m.apply("classic")


def test_group_styles_keep_todays_literals():
    g = theme.CLASSIC_GROUP_STYLES
    assert "rgba(255, 140, 0, 0.15)" in g[("xy", "body", True)]
    assert "#C2D9FF" in g[("z", "body", True)]
    assert "border: 1px solid #00A000" in g[("time", "frame", True)]
    assert "palette(mid)" in g[("xy", "frame", False)]
    assert g[("xy", "body", False)] == ""


@pytest.mark.parametrize("axis", ["xy", "z", "time"])
def test_group_border_is_the_colour_of_its_band(axis):
    # Fixed colours, the same on every machine: the system accent (palette(highlight)) is any colour the user picked.
    border = theme.CLASSIC_GROUP_STYLES[(axis, "frame", True)].split("border: 1px solid ", 1)[1].split(";", 1)[0]
    band = theme.CLASSIC_GROUP_STYLES[(axis, "body", True)].split("background-color: rgba(", 1)[1].split(")", 1)[0]
    red, green, blue = (int(v) for v in band.split(",")[:3])
    assert QColor(border) == QColor(red, green, blue), axis


@pytest.mark.parametrize(
    "background, extra", [("#C2C2FF", ""), ("#C2FFC2", ""), ("#FFD9B3", ""), ("#C2D9FF", ""), ("#FFB0B0", "")]
)
def test_light_fill_text_is_readable_in_every_state(background, extra):
    sheet = theme._light_fill(background, extra)
    assert f"color: {theme._FILL_TEXT};" in sheet and f"*:disabled {{ color: {theme._FILL_TEXT_DISABLED}; }}" in sheet
    assert theme.contrast_ratio(theme._FILL_TEXT, background) >= 4.5
    # Disabled text: readable, and still plainly lighter than the enabled text.
    assert theme.contrast_ratio(theme._FILL_TEXT_DISABLED, background) >= 3.5
    assert theme.contrast_ratio(theme._FILL_TEXT_DISABLED, theme._FILL_TEXT) >= 2.5


@pytest.mark.parametrize("axis", ["xy", "z", "time"])
def test_group_band_buttons_and_inputs_pin_dark_text(axis):
    body = theme.CLASSIC_GROUP_STYLES[(axis, "body", True)]
    for selector in ("QFrame QPushButton {", "QFrame QComboBox, QFrame QSpinBox, QFrame QDoubleSpinBox {"):
        rule = body.split(selector, 1)[1].split("}", 1)[0]
        assert "color: black;" in rule, (axis, selector)
    assert "QFrame QPushButton:disabled" in body
    assert "QFrame QComboBox:disabled, QFrame QSpinBox:disabled, QFrame QDoubleSpinBox:disabled" in body


def test_indicator_class_palettes_follow_the_application_palette(qapp):
    # Windows dark mode hands QCheckBox/QRadioButton a class palette whose Base is the accent; Fusion fills every
    # indicator with Base, so checked and unchecked boxes would look the same.
    original_style = qapp.style().name()
    qapp.setStyle("Fusion")  # as main_hcs.py
    accent = QPalette(qapp.palette())
    accent.setColor(QPalette.Base, Qt.magenta)
    qapp.setPalette(accent, "QCheckBox")
    qapp.setPalette(accent, "QRadioButton")
    m = theme.install(qapp, "classic")
    try:
        m.apply("classic")
        for cls in ("QCheckBox", "QRadioButton"):
            assert QApplication.palette(cls) == qapp.palette(), cls
        m.apply("dark")
        for cls in ("QCheckBox", "QRadioButton"):
            assert QApplication.palette(cls).color(QPalette.Base) == qapp.palette().color(QPalette.Base), cls
    finally:
        m.apply("classic")
        qapp.setStyle(original_style)


# The window colour Classic status text sits on (Fusion's light palette, Windows dark mode's) and the warning
# orange set_role picks for it.
CLASSIC_WINDOWS = (("#f0f0f0", theme._STATUS_WARN_ON_LIGHT), ("#1e1e1e", theme._STATUS_WARN_ON_DARK))


def test_classic_status_warn_reads_on_light_and_dark_windows():
    for window, warn in CLASSIC_WINDOWS:
        assert theme.contrast_ratio(warn, window) >= 4.5, window


def _set_app_window(qapp, base, colour):
    palette = QPalette(base)
    palette.setColor(QPalette.Window, QColor(colour))
    qapp.setPalette(palette)
    qapp.processEvents()  # the theme hears of the change on its hidden window, through the event loop


def test_classic_status_warn_follows_the_window_colour(qapp):
    theme.install(qapp, "classic")
    original = QPalette(qapp.palette())
    label = QLabel("Workflow paused - click Resume to continue")
    try:
        for window, warn in CLASSIC_WINDOWS:
            _set_app_window(qapp, original, window)
            theme.set_role(label, "status-warn")
            assert label.styleSheet() == f"color: {warn};", window
    finally:
        qapp.setPalette(original)
    theme.set_role(label, "status-neutral")  # roles without a dark-window literal keep theirs
    assert label.styleSheet() == "color: palette(window-text);"


def test_classic_palette_roles_are_restyled_when_the_palette_changes(qapp, qtbot):
    # An OS colour-scheme switch changes the application palette while a status may be on screen; a widget with a
    # stylesheet keeps the palette it was polished with, so the roles that depend on it are styled again.
    theme.install(qapp, "classic")
    original = QPalette(qapp.palette())
    (light, light_warn), (dark, dark_warn) = CLASSIC_WINDOWS
    warn, ok = QLabel("Workflow paused - click Resume to continue"), QLabel("Workflow completed successfully")
    qtbot.add_widget(warn)
    qtbot.add_widget(ok)
    try:
        _set_app_window(qapp, original, light)
        theme.set_role(warn, "status-warn")
        theme.set_role(ok, "status-ok")
        assert warn.styleSheet() == f"color: {light_warn};"
        _set_app_window(qapp, original, dark)
        assert warn.styleSheet() == f"color: {dark_warn};"
        _set_app_window(qapp, original, light)
        assert warn.styleSheet() == f"color: {light_warn};"
        assert ok.property("_classicPaletteRole") is None and ok.styleSheet() == "color: green;"
        for role in ("status-neutral", "status-info"):  # palette(...) colours, re-resolved by the restyle
            theme.set_role(ok, role)
            assert ok.property("_classicPaletteRole") == role
        # No longer palette-dependent: a later change leaves it alone.
        theme.set_role(warn, "status-ok")
        assert warn.property("_classicPaletteRole") is None
        _set_app_window(qapp, original, dark)
        assert warn.styleSheet() == "color: green;"
    finally:
        qapp.setPalette(original)


def test_the_palette_hook_is_handed_palette_changes_not_every_event(qapp, monkeypatch):
    # An event filter on the application is a global one: every event of every widget, each a call into Python on
    # the GUI thread. The hook listens on a hidden window of its own, which Qt still tells of palette changes.
    seen = []
    original_filter = theme.ThemeManager.eventFilter

    def spy(self, obj, event):
        seen.append(obj)
        return original_filter(self, obj, event)

    monkeypatch.setattr(theme.ThemeManager, "eventFilter", spy)
    monkeypatch.setattr(theme, "_manager", None)
    m = theme.manager()
    other = QWidget()
    QApplication.sendEvent(other, QEvent(QEvent.User))
    assert other not in seen and qapp not in seen
    original = QPalette(qapp.palette())
    try:
        _set_app_window(qapp, original, "#123456")  # a change on any machine, light or dark
        assert m._palette_watch in seen
    finally:
        qapp.setPalette(original)


def test_classic_status_neutral_and_info_follow_the_palette(qapp):
    theme.install(qapp, "classic")
    label = QLabel("Ready")
    theme.set_role(label, "status-neutral")
    assert "palette(window-text)" in label.styleSheet() and "black" not in label.styleSheet()
    theme.set_role(label, "status-info")
    assert "palette(link)" in label.styleSheet() and "blue" not in label.styleSheet()


def test_style_group_classic_and_dark(qapp):
    m = theme.install(qapp, "classic")
    f = QFrame()
    theme.style_group(f, "time", "frame", True)
    assert f.styleSheet() == theme.CLASSIC_GROUP_STYLES[("time", "frame", True)]
    m.apply("dark")
    try:
        theme.style_group(f, "time", "frame", False)
        assert f.styleSheet() == "" and f.property("role") == "group" and f.property("active") is False
    finally:
        m.apply("classic")


def test_flexible_multipoint_drop_clears_the_dark_highlight(qapp):
    from unittest.mock import MagicMock
    import control.widgets as widgets

    m = theme.install(qapp, "dark")
    try:
        w = QFrame()
        theme.set_drop_target_feedback(w, True)
        event = MagicMock()
        event.mimeData().hasUrls.return_value = False
        widgets.FlexibleMultiPointWidget.dropEvent(w, event)
        assert w.property("dropTarget") is False
    finally:
        m.apply("classic")


def test_checked_primary_button_still_looks_disabled():
    # Same specificity, so the later rule wins: :disabled must come after :checked.
    qss = theme.build_stylesheet(theme.DARK, 1.0, None)
    assert qss.index('QPushButton[role="primary"]:checked') < qss.index('QPushButton[role="primary"]:disabled')
