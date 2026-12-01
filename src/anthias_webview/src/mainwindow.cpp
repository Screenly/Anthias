#include <QGuiApplication>
#include <QScreen>

#include "mainwindow.h"
#include "view.h"


MainWindow::MainWindow() : QMainWindow()
{
    view = new View(this);
    setCentralWidget(view);
#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
    // Re-emit VideoView's EOF up to MainWindow so D-Bus
    // ExportAllSignals exposes a single ``videoEnded`` signal on
    // ``/Anthias`` (the same object path Python subscribes to for
    // the existing slots).
    connect(view, &View::videoEnded, this, &MainWindow::videoEnded);
#endif
    // NOTE: the window is shown (showFullScreen) by main() after
    // construction, not here — showing in both places double-committed
    // the surface and tripped a wlroots xdg_surface warning under cage.
}

void MainWindow::loadPage(const QString &uri, bool skipSslVerify)
{
    view->loadPage(uri, skipSslVerify);
}

void MainWindow::loadImage(const QString &uri, bool skipSslVerify)
{
    view->loadImage(uri, skipSslVerify);
}

void MainWindow::setReloadInterval(int seconds)
{
    view->setReloadInterval(seconds);
}

void MainWindow::setRequestHeaders(const QString &headersJson)
{
    view->setRequestHeaders(headersJson);
}

void MainWindow::setInteractive(bool enabled)
{
    view->setInteractive(enabled);
}

void MainWindow::setPageIsolated(bool isolated)
{
    view->setPageIsolated(isolated);
}

void MainWindow::setAllowedSites(const QString &sitesJson)
{
    view->setAllowedSites(sitesJson);
}

qint64 MainWindow::msSinceInput()
{
    return view->msSinceInput();
}

quint64 MainWindow::blockedTapCount()
{
    return view->blockedTapCount();
}

void MainWindow::resetSession()
{
    view->resetSession();
}

#if QT_VERSION >= QT_VERSION_CHECK(6, 0, 0)
void MainWindow::playVideo(const QString &uri, const QVariantMap &options)
{
    view->playVideo(uri, options);
}

void MainWindow::stopVideo()
{
    view->stopVideo();
}
#endif
