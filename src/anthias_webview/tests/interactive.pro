# Full View regressions: needs QtWebEngine, unlike tests.pro.
TEMPLATE = app
TARGET = InteractiveTests
QT += core gui widgets network testlib webenginecore webenginewidgets dbus
CONFIG += c++17 console testcase
SOURCES += test_interactive.cpp ../src/view.cpp ../src/rotation.cpp ../src/image_fallback.cpp
HEADERS += ../src/view.h ../src/rotation.h ../src/image_fallback.h
INCLUDEPATH += ../src
greaterThan(QT_MAJOR_VERSION, 5) {
    QT += multimedia quickwidgets
    SOURCES += ../src/videoview.cpp
    HEADERS += ../src/videoview.h
    RESOURCES += ../src/videoview.qrc
}
