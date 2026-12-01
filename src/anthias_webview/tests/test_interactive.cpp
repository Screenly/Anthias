#include <QApplication>
#include <QElapsedTimer>
#include <QMouseEvent>
#include <QNetworkProxy>
#include <QPointer>
#include <QSignalSpy>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTest>
#include <QWebEngineProfile>
#include <QWebEngineScript>
#include <QWidget>
#include <memory>

#include "view.h"

// Counts the mouse presses that actually reach it.
class PressProbe : public QWidget
{
public:
    int presses = 0;

protected:
    void mousePressEvent(QMouseEvent* event) override
    {
        ++presses;
        QWidget::mousePressEvent(event);
    }
};

class TestInteractive : public QObject
{
    Q_OBJECT

    QTcpServer server;
    QHash<QByteArray, int> requests;
    QHash<QByteArray, QByteArray> requestHeaders;

    QString url(const QString& path) const
    {
        return QStringLiteral("http://127.0.0.1:%1%2")
            .arg(server.serverPort()).arg(path);
    }

    bool waitForLoad(View& view)
    {
        if (!view.pageLoadConnection) {
            return view.pendingPageUri.isEmpty();
        }
        QSignalSpy finished(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        return finished.wait(10000) && finished.last().at(0).toBool();
    }

    struct ScriptResult {
        QVariant value;
        bool done = false;
    };

    std::shared_ptr<ScriptResult> evaluate(View& view, const QString& script)
    {
        auto result = std::make_shared<ScriptResult>();
        view.currentWebView->page()->runJavaScript(script,
            QWebEngineScript::ApplicationWorld,
            [result](const QVariant& value) {
                result->value = value;
                result->done = true;
            });
        return result;
    }

private slots:
    void initTestCase()
    {
        QNetworkProxy::setApplicationProxy(QNetworkProxy::NoProxy);
        QVERIFY(server.listen(QHostAddress::LocalHost));
        connect(&server, &QTcpServer::newConnection, this, [this]() {
            while (auto* socket = server.nextPendingConnection()) {
                connect(socket, &QTcpSocket::disconnected, socket,
                    &QObject::deleteLater);
                connect(socket, &QTcpSocket::readyRead, this, [this, socket]() {
                    QByteArray request = socket->property("request").toByteArray();
                    request += socket->readAll();
                    socket->setProperty("request", request);
                    if (!request.contains("\r\n\r\n")
                        || socket->property("answered").toBool()) {
                        return;
                    }
                    socket->setProperty("answered", true);
                    const QByteArray path = request.split(' ').value(1);
                    ++requests[path];
                    requestHeaders[path] = request;
                    QByteArray response;
                    if (path == "/redirect") {
                        // Same-origin clicked link, off-origin destination.
                        response = "HTTP/1.1 302 Found\r\nLocation: http://localhost:"
                            + QByteArray::number(server.serverPort())
                            + "/offsite\r\nContent-Length: 0\r\n";
                    } else if (path == "/hop") {
                        // The asset's own address redirects to another
                        // origin (think http -> https) when it loads.
                        response = "HTTP/1.1 302 Found\r\nLocation: http://localhost:"
                            + QByteArray::number(server.serverPort())
                            + "/landing\r\nContent-Length: 0\r\n";
                    } else if (path == "/meta") {
                        // Content that sends the screen off-origin a
                        // second after the page has finished loading.
                        const QByteArray body = "<html><head>"
                            "<meta http-equiv='refresh' content='1;url=http://localhost:"
                            + QByteArray::number(server.serverPort())
                            + "/offsite'></head><body>kiosk</body></html>";
                        response = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                            "Content-Length: " + QByteArray::number(body.size())
                            + "\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                            + body;
                    } else {
                        const QByteArray body = "<html><body>kiosk"
                            "<a id='redirect' href='/redirect'>leave</a>"
                            "<a id='same' href='/same'>stay</a></body></html>";
                        response = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                            "Content-Length: " + QByteArray::number(body.size())
                            + "\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                            + body;
                    }
                    if (path == "/redirect" || path == "/hop") {
                        response += "Connection: close\r\n\r\n";
                    }
                    socket->write(response);
                    socket->disconnectFromHost();
                });
            }
        });
    }

    void init()
    {
        requests.clear();
        requestHeaders.clear();
    }

    void sameOriginLinksWorkButOffOriginRedirectsDoNot()
    {
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        QCOMPARE(view.currentWebView->url(), QUrl(url("/start")));

        QSignalSpy sameFinished(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            "document.getElementById('same').click()");
        QVERIFY(sameFinished.wait(10000));
        QCOMPARE(view.currentWebView->url(), QUrl(url("/same")));
        QSignalSpy finished(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            "document.getElementById('redirect').click()");
        QTRY_COMPARE(requests.value("/redirect"), 1);
        QTRY_VERIFY(!finished.isEmpty());
        QCOMPARE(requests.value("/offsite"), 0);
    }

    void assetThatRedirectsOnLoadStillLoadsAndKeepsItsLinks()
    {
        // The viewer opens the gate right after loadPage, before the
        // asset's own redirect arrives; that redirect must still be
        // followed, and the site it lands on counts as the asset's.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/hop"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        const QString landing = QStringLiteral("http://localhost:%1/landing")
            .arg(server.serverPort());
        QCOMPARE(view.currentWebView->url(), QUrl(landing));

        QSignalSpy sameFinished(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            "document.getElementById('same').click()");
        QVERIFY(sameFinished.wait(10000));
        QCOMPARE(view.currentWebView->url(),
            QUrl(QStringLiteral("http://localhost:%1/same").arg(server.serverPort())));
    }

    void allowedSitesLetTheOperatorOpenOtherSites()
    {
        // The same off-origin redirect the default rule blocks is
        // followed once the operator lists that site.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setAllowedSites(QStringLiteral("[\"localhost\"]"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));

        view.currentWebView->page()->runJavaScript(
            "document.getElementById('redirect').click()");
        QTRY_COMPARE(requests.value("/offsite"), 1);
    }

    void metaRefreshAfterLoadCannotLeaveTheSite()
    {
        // The exception for the asset's own redirects ends when its load
        // finishes; a meta refresh the page sets later is a navigation
        // like any other and must stay on the site.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        view.currentWebView->page()->runJavaScript(QStringLiteral(
            "var m = document.createElement('meta');"
            "m.httpEquiv = 'refresh';"
            "m.content = '0;url=http://localhost:%1/offsite';"
            "document.head.appendChild(m);").arg(server.serverPort()));
        QTest::qWait(2500);
        QCOMPARE(requests.value("/offsite"), 0);
    }

    void delayedMetaRefreshCannotLeaveTheSite()
    {
        // A refresh the asset's own markup schedules for after the load
        // finishes is the page's doing, not part of the asset's own
        // redirects, and must stay on the site.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/meta"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        QTest::qWait(2500);
        QCOMPARE(requests.value("/offsite"), 0);
        QCOMPARE(view.currentWebView->url(), QUrl(url("/meta")));

        // The same refresh is followed once the operator allows the
        // site, so the check above did not pass for want of a refresh.
        view.setAllowedSites(QStringLiteral("[\"localhost\"]"));
        view.loadPage(url("/meta"));
        QVERIFY(waitForLoad(view));
        QTRY_COMPARE_WITH_TIMEOUT(requests.value("/offsite"), 1, 5000);
    }

    void resetDoesNotWaitForAStalledCacheClear()
    {
        // Qt forbids navigating on a profile until clearHttpCache()
        // reports completion, which a slow or stuck clear may never do.
        // The reset must not depend on that report: it swaps in a fresh
        // profile and loads straight away.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        QPointer<QWebEngineProfile> used = view.currentWebView->page()->profile();
        // A clear that never reports back. Not a QSignalBlocker: the
        // reset deletes this profile before the blocker would unblock it.
        used->blockSignals(true);
        used->clearHttpCache();

        const int loads = requests.value("/start");
        QElapsedTimer elapsed;
        elapsed.start();
        view.resetSession();
        QWebEngineProfile* fresh = view.currentWebView->page()->profile();
        QVERIFY(fresh != used);
        QVERIFY(fresh->isOffTheRecord());
        QVERIFY(waitForLoad(view));
        // Well inside the five seconds the old reset waited for the
        // completion signal.
        QVERIFY2(elapsed.elapsed() < 4000,
            qPrintable(QString::number(elapsed.elapsed())));
        QCOMPARE(requests.value("/start"), loads + 1);
        QCOMPARE(view.currentWebView->url(), QUrl(url("/start")));
        // The stalled profile is discarded, not kept alive by the clear.
        QTRY_VERIFY(used.isNull());

        // The fresh page still keeps the visitor on the asset's site.
        QSignalSpy finished(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            "document.getElementById('redirect').click()");
        QTRY_COMPARE(requests.value("/redirect"), 1);
        QTRY_VERIFY(!finished.isEmpty());
        QCOMPARE(requests.value("/offsite"), 0);
    }

    void resetClearsEverySiteAndResumesAutoRefresh()
    {
        // A visitor leaves data on the asset's site and on an allowed
        // site. The reset discards the isolated profile, so both are gone,
        // not just the site on screen at reset time.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setReloadInterval(1);
        view.setAllowedSites(QStringLiteral("[\"localhost\"]"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        const QString other =
            QStringLiteral("http://localhost:%1/same").arg(server.serverPort());

        // Run a script in the page and wait for its result (no QTRY_* in
        // lambdas: those macros return from the enclosing function).
        auto run = [&](const QString& script) -> QVariant {
            auto r = evaluate(view, script);
            QTest::qWaitFor([&]() { return r->done; }, 5000);
            return r->value;
        };
        auto setVisitor = [&](const char* value) {
            run(QStringLiteral("localStorage.setItem('visitor', '%1'); true")
                    .arg(value));
        };
        auto visitorIsGone = [&]() {
            return run("localStorage.getItem('visitor') === null").toBool();
        };
        setVisitor("a");
        QSignalSpy toOther(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            QStringLiteral("location.href = '%1'").arg(other));
        QVERIFY(toOther.wait(10000));
        QCOMPARE(view.currentWebView->url(), QUrl(other));
        setVisitor("b");

        QWebEngineProfile* visitorProfile = view.currentWebView->page()->profile();
        QVERIFY(visitorProfile->isOffTheRecord());
        view.resetSession();
        QVERIFY(waitForLoad(view));
        QCOMPARE(view.currentWebView->url(), QUrl(url("/start")));
        QVERIFY(view.currentWebView->page()->profile() != visitorProfile);
        QVERIFY(visitorIsGone());

        QSignalSpy backToOther(view.currentWebView->page(), &QWebEnginePage::loadFinished);
        view.currentWebView->page()->runJavaScript(
            QStringLiteral("location.href = '%1'").arg(other));
        QVERIFY(backToOther.wait(10000));
        QVERIFY(visitorIsGone());

        QCOMPARE(view.pendingReloadIntervalS, 1);
        QVERIFY(view.reloadTimer && view.reloadTimer->isActive());
    }

    void commandsRightAfterResetJustWork()
    {
        // The reset is synchronous: a playlist transition straight after
        // it loads normally, back on the persistent default profile.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));

        view.resetSession();
        view.setRequestHeaders("{\"X-Kiosk\":\"next\"}");
        view.setInteractive(false);
        view.setPageIsolated(false);
        view.loadPage(url("/next"));
        view.setReloadInterval(7);
        QVERIFY(waitForLoad(view));
        QCOMPARE(view.currentWebView->url(), QUrl(url("/next")));
        QCOMPARE(view.currentWebView->page()->profile(),
            QWebEngineProfile::defaultProfile());
        QVERIFY(!view.isolatedProfile);
        QCOMPARE(view.pendingReloadIntervalS, 7);
        QVERIFY(requestHeaders.value("/next").toLower().contains("x-kiosk: next"));
        QCOMPARE(view.msSinceInput(), qint64(-1));
    }

    void everyInteractiveVisitGetsAFreshProfile()
    {
        // An interactive page shown again after an image (which closes
        // the gate without loading a page), or straight after another
        // interactive page, must not reuse the previous visit's profile.
        View view(nullptr);
        view.resize(800, 600);
        view.show();
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        QPointer<QWebEngineProfile> first = view.isolatedProfile;
        QVERIFY(first);

        view.setInteractive(false);
        view.setPageIsolated(true);
        view.loadPage(url("/start"));
        view.setInteractive(true);
        QVERIFY(waitForLoad(view));
        QVERIFY(view.isolatedProfile);
        QVERIFY(view.isolatedProfile != first.data());
        QVERIFY(view.currentWebView->page()->profile()->isOffTheRecord());
        QTRY_VERIFY(first.isNull());
    }

    void closedGateCountsAndSwallowsPresses()
    {
        // Touch to start relies on this: with the gate closed a press is
        // swallowed (nothing reaches the page) but counted, so the viewer
        // can see it and jump to the touch home asset.
        View view(nullptr);
        view.setInteractive(false);
        PressProbe probe;
        probe.resize(100, 100);
        probe.show();
        QVERIFY(QTest::qWaitForWindowExposed(&probe));

        const quint64 before = view.blockedTapCount();
        QTest::mousePress(&probe, Qt::LeftButton);
        QTest::mouseRelease(&probe, Qt::LeftButton);
        QCOMPARE(view.blockedTapCount(), before + 1);
        QCOMPARE(probe.presses, 0);

        // Open, presses pass through and are no longer counted.
        view.setInteractive(true);
        QTest::mousePress(&probe, Qt::LeftButton);
        QTest::mouseRelease(&probe, Qt::LeftButton);
        QCOMPARE(view.blockedTapCount(), before + 1);
        QCOMPARE(probe.presses, 1);
    }

    void closedGateCountsATouchOnce()
    {
        // A tap arrives as a touch and, when the touch isn't taken, as a
        // mouse press Qt synthesizes from it. Ignored-touch telemetry
        // must see one tap, not two.
        View view(nullptr);
        view.setInteractive(false);
        PressProbe probe;
        probe.resize(100, 100);
        probe.show();
        QVERIFY(QTest::qWaitForWindowExposed(&probe));

        // QTouchDevice* on Qt 5, QPointingDevice* on Qt 6.
        auto* touch = QTest::createTouchDevice();
        const quint64 before = view.blockedTapCount();
        QTest::touchEvent(&probe, touch).press(0, QPoint(10, 10));
        QTest::touchEvent(&probe, touch).release(0, QPoint(10, 10));
        QCoreApplication::processEvents();
        QCOMPARE(view.blockedTapCount(), before + 1);
        QCOMPARE(probe.presses, 0);
    }
};

QTEST_MAIN(TestInteractive)
#include "test_interactive.moc"
