#pragma once

#include <QDeadlineTimer>
#include <QElapsedTimer>
#include <QImage>
#include <QLibrary>
#include <QMap>
#include <QMutex>
#include <QObject>
#include <QSize>
#include <QString>
#include <QWaitCondition>

#include <atomic>
#include <cstdint>

class QTimer;

class MltRuntime final : public QObject
{
    Q_OBJECT

public:
    static constexpr int PlaybackPrefillFrames = 4;

    explicit MltRuntime(QObject *parent = nullptr);
    ~MltRuntime() override;

public slots:
    void openGraph(
        const QString &graphPath,
        const QString &runtimeRoot,
        const QString &mltLibrary,
        const QString &mltRepository,
        const QString &mltData,
        bool sourceHdr,
        bool outputHdr,
        int initialFrame,
        quint64 requestId);
    void play(quint64 requestId);
    void playRange(int startFrame, int endFrame, quint64 requestId);
    void pause(quint64 requestId);
    void seek(int frame, quint64 requestId);
    void setPlaybackRate(double rate);
    void setVolume(double volume);
    void setPreviewSize(int width, int height);
    void close(quint64 requestId);
    void shutdown();

signals:
    void frameReady(const QImage &image, int frame, int duration, quint64 requestId);
    void durationChanged(int duration, quint64 requestId);
    void playingChanged(bool playing, quint64 requestId);
    void bufferStateChanged(bool buffering, int bufferedFrames, quint64 requestId);
    void framesDropped(int count, quint64 requestId);
    void errorOccurred(const QString &message, quint64 requestId);

private:
    using MltRepository = void *;
    using MltProfile = void *;
    using MltProducer = void *;
    using MltLink = void *;
    using MltService = void *;
    using MltFrame = void *;
    using MltConsumer = void *;
    using MltProperties = void *;
    using MltEvent = void *;
    using MltPosition = std::int64_t;

    struct MltEventData {
        union {
            int integer;
            void *pointer;
        } value;
    };

    struct RenderedFrame {
        QImage image;
        int position = 0;
    };

    enum MltImageFormat {
        ImageNone = 0,
        ImageRgb = 1,
        ImageRgba = 2,
        ImageRgba64 = 10,
    };

    struct Api {
        using FactoryInit = MltRepository (*)(const char *);
        using ProfileInit = MltProfile (*)(const char *);
        using ProfileClose = void (*)(MltProfile);
        using FactoryProducer = MltProducer (*)(MltProfile, const char *, const void *);
        using FactoryConsumer = MltConsumer (*)(MltProfile, const char *, const void *);
        using FactoryLink = MltLink (*)(const char *, const void *);
        using ChainInit = MltProducer (*)(MltProfile);
        using ChainSetSource = void (*)(MltProducer, MltProducer);
        using ChainAttach = int (*)(MltProducer, MltLink);
        using LinkClose = void (*)(MltLink);
        using ProducerProperties = MltProperties (*)(MltProducer);
        using ProducerService = MltService (*)(MltProducer);
        using ProducerSeek = int (*)(MltProducer, MltPosition);
        using ProducerLength = MltPosition (*)(MltProducer);
        using ProducerFps = double (*)(MltProducer);
        using ProducerSetSpeed = int (*)(MltProducer, double);
        using ProducerClose = void (*)(MltProducer);
        using ServiceGetFrame = int (*)(MltService, MltFrame *, int);
        using FrameGetImage = int (*)(MltFrame, std::uint8_t **, MltImageFormat *, int *, int *, int);
        using FrameGetPosition = MltPosition (*)(MltFrame);
        using FrameClose = void (*)(MltFrame);
        using ConsumerProperties = MltProperties (*)(MltConsumer);
        using ConsumerConnect = int (*)(MltConsumer, MltService);
        using ConsumerStart = int (*)(MltConsumer);
        using ConsumerStop = int (*)(MltConsumer);
        using ConsumerClose = void (*)(MltConsumer);
        using PropertiesSet = int (*)(MltProperties, const char *, const char *);
        using PropertiesSetInt = int (*)(MltProperties, const char *, int);
        using EventListener = void (*)(MltProperties, void *, MltEventData);
        using EventsListen = MltEvent (*)(
            MltProperties,
            void *,
            const char *,
            EventListener);
        using EventsDisconnect = void (*)(MltProperties, void *);
        using EventDataToFrame = MltFrame (*)(MltEventData);

        FactoryInit factoryInit = nullptr;
        ProfileInit profileInit = nullptr;
        ProfileClose profileClose = nullptr;
        FactoryProducer factoryProducer = nullptr;
        FactoryConsumer factoryConsumer = nullptr;
        FactoryLink factoryLink = nullptr;
        ChainInit chainInit = nullptr;
        ChainSetSource chainSetSource = nullptr;
        ChainAttach chainAttach = nullptr;
        LinkClose linkClose = nullptr;
        ProducerProperties producerProperties = nullptr;
        ProducerService producerService = nullptr;
        ProducerSeek producerSeek = nullptr;
        ProducerLength producerLength = nullptr;
        ProducerFps producerFps = nullptr;
        ProducerSetSpeed producerSetSpeed = nullptr;
        ProducerClose producerClose = nullptr;
        ServiceGetFrame serviceGetFrame = nullptr;
        FrameGetImage frameGetImage = nullptr;
        FrameGetPosition frameGetPosition = nullptr;
        FrameClose frameClose = nullptr;
        ConsumerProperties consumerProperties = nullptr;
        ConsumerConnect consumerConnect = nullptr;
        ConsumerStart consumerStart = nullptr;
        ConsumerStop consumerStop = nullptr;
        ConsumerClose consumerClose = nullptr;
        PropertiesSet propertiesSet = nullptr;
        PropertiesSetInt propertiesSetInt = nullptr;
        EventsListen eventsListen = nullptr;
        EventsDisconnect eventsDisconnect = nullptr;
        EventDataToFrame eventDataToFrame = nullptr;
    };

    template<typename T>
    bool resolve(T &target, const char *name)
    {
        target = reinterpret_cast<T>(m_library.resolve(name));
        if (!target) {
            emit errorOccurred(
                QStringLiteral("MLT runtime is missing symbol: %1").arg(QString::fromLatin1(name)),
                m_requestId.load(std::memory_order_acquire));
            return false;
        }
        return true;
    }

    bool loadApi(const QString &mltLibrary);
    void closeGraph();
    void performPendingSeek();
    bool seekImmediately(int frame);
    bool startConfiguredPlayback();
    bool startPlaybackConsumer();
    void closePlaybackConsumer();
    bool beginConsumerCallback(int &generation);
    void endConsumerCallback();
    void waitForConsumerCallbacks();
    bool decodeStillFrame(int frame);
    void updatePreviewSize();
    bool readFrameImage(MltFrame frame, int position, QImage &image);
    static void onFrameShown(
        MltProperties owner,
        void *listenerData,
        MltEventData eventData);
    void beginPresentation(int generation);
    void presentNextFrame();
    void deliverPresentationFrame(const QImage &image, int frame, int generation);
    void setPlaying(bool playing);
    void setBufferState(bool buffering, int bufferedFrames);

    QLibrary m_library;
    QString m_runtimeRoot;
    Api m_api;
    MltRepository m_repository = nullptr;
    MltProfile m_previewProfile = nullptr;
    MltProducer m_previewProducer = nullptr;
    MltProducer m_playbackProducer = nullptr;
    MltLink m_timeRemapLink = nullptr;
    MltConsumer m_previewConsumer = nullptr;
    MltEvent m_frameShowEvent = nullptr;
    int m_position = 0;
    int m_duration = 0;
    int m_playbackStart = 0;
    int m_playbackEnd = 0;
    int m_playbackOrigin = 0;
    int m_playbackFrames = 0;
    int m_pendingSeekFrame = -1;
    bool m_seekScheduled = false;
    double m_fps = 30.0;
    double m_rate = 1.0;
    double m_volume = 1.0;
    bool m_playing = false;
    bool m_buffering = false;
    int m_bufferedFrames = 0;
    bool m_sourceHdr = false;
    bool m_outputHdr = false;
    int m_previewWidth = 960;
    int m_previewHeight = 540;
    QSize m_viewportSize{960, 540};
    QSize m_profileSize;
    std::atomic<int> m_frameDuration{0};
    std::atomic<int> m_frameWidth{960};
    std::atomic<int> m_frameHeight{540};
    std::atomic<bool> m_frameSourceHdr{false};
    std::atomic<bool> m_frameOutputHdr{false};
    std::atomic<quint64> m_requestId{0};
    std::atomic<int> m_consumerGeneration{0};
    std::atomic<bool> m_playbackConsumerActive{false};
    std::atomic<int> m_consumerCallbacksInFlight{0};
    std::atomic<int> m_presentationStartGeneration{-1};
    std::atomic<int> m_audioClockPosition{0};
    std::atomic<int> m_renderQueueCapacity{60};
    QMutex m_renderedFramesMutex;
    QWaitCondition m_renderQueueNotFull;
    QMultiMap<int, RenderedFrame> m_renderedFrames;
    QMutex m_consumerCallbacksMutex;
    QWaitCondition m_consumerCallbacksDrained;
    QTimer *m_presentationTimer = nullptr;
    QElapsedTimer m_cadenceClock;
    QDeadlineTimer m_missingFrameDeadline;
    qint64 m_nextCadenceDeadlineNs = 0;
    int m_expectedPresentationPosition = 0;
    int m_lastPresentationPosition = -1;
    int m_presentationGeneration = -1;
    bool m_waitingForMissingFrame = false;
};
