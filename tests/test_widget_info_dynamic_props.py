"""Regression: get_widget_info must pass str names to QObject.property().

PySide6 6.12 rejects QByteArray from dynamicPropertyNames() (issue #1).
"""

from PySide6.QtWidgets import QApplication, QLabel

from pyside6_mcp.bridge import _qt_widget_info, _widget_id


def test_qt_widget_info_reads_dynamic_properties_via_str_name():
    app = QApplication.instance() or QApplication([])
    assert app is not None

    label = QLabel("x")
    label.setObjectName("label")
    label.setProperty("foo", 1)
    wid = _widget_id(label)

    info = _qt_widget_info(wid)

    assert "error" not in info
    assert info["dynamic_properties"]["foo"] == "1"
