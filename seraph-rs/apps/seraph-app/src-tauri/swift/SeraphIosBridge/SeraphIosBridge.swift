import AVFoundation
import Accelerate
import AppIntents
import Darwin
import Foundation
import Speech
import Security
import UIKit
import UserNotifications

public typealias SeraphIosRmsCallback = @convention(c) (Float) -> Void
public typealias SeraphIosTranscriptCallback = @convention(c) (UnsafePointer<CChar>, Bool) -> Void
public typealias SeraphIosAudioReadyCallback = @convention(c) (UnsafePointer<UInt8>, Int32) -> Void
public typealias SeraphIosVoiceErrorCallback = @convention(c) (UnsafePointer<CChar>) -> Void
public typealias SeraphIosPlaybackCallback = @convention(c) (Bool) -> Void
public typealias SeraphIosActionButtonCallback = @convention(c) () -> Void

private let keychainService = "quest.seraph.mobile.pairing"
private let keychainAccount = "tailscale_pairing_v1"

private final class IosBridgeCore {
    static let shared = IosBridgeCore()

    private let lock = NSLock()
    private let audioQueue = DispatchQueue(label: "quest.seraph.ios.audio")
    private let tapQueue = DispatchQueue(label: "quest.seraph.ios.tap", qos: .userInteractive)

    var rmsCallback: SeraphIosRmsCallback?
    var transcriptCallback: SeraphIosTranscriptCallback?
    var audioReadyCallback: SeraphIosAudioReadyCallback?
    var errorCallback: SeraphIosVoiceErrorCallback?
    var playbackCallback: SeraphIosPlaybackCallback?
    var actionButtonCallback: SeraphIosActionButtonCallback?

    private var captureEngine: AVAudioEngine?
    private var capturedSamples: [Int16] = []
    private var captureSampleRate: Double = 16000.0
    private var speechRecognizer: SFSpeechRecognizer?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var vocabularyTerms: [String] = []
    private var voiceLanguage: String = "auto"
    private var lastPartialTranscript: String = ""
    private var pendingFallbackSamples: [Int16] = []
    private var pendingFallbackRate: Double = 16000.0
    private var awaitingSpeechFinal = false
    private var didEmitFinalTranscript = false
    private var isCapturing = false
    private var isStartingCapture = false
    private var captureGeneration: UInt64 = 0
    private var lastRmsAt: CFAbsoluteTime = 0

    private var playbackEngine: AVAudioEngine?
    private var playerNode: AVAudioPlayerNode?
    private var connectedFormat: AVAudioFormat?
    private var playbackGeneration: UInt64 = 0
    private var scheduledChunks: Int = 0
    private var pendingActionVoiceLaunch = false

    func triggerActionVoiceFromShortcut() {
        lock.lock()
        let cb = actionButtonCallback
        if cb == nil {
            pendingActionVoiceLaunch = true
        }
        lock.unlock()
        cb?()
    }

    func consumePendingActionVoice() -> Bool {
        lock.lock()
        let wasPending = pendingActionVoiceLaunch
        pendingActionVoiceLaunch = false
        lock.unlock()
        return wasPending
    }

    func appleSpeechAvailable() -> Bool {
        return resolveRecognizer()?.isAvailable ?? false
    }

    func setVoiceLanguage(_ lang: String) {
        let cleaned = lang.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        lock.lock()
        voiceLanguage = cleaned.isEmpty ? "auto" : cleaned
        lock.unlock()
    }

    private func deactivateAudioSessionIfIdle() {
        lock.lock()
        let idle = !isCapturing && !isStartingCapture && scheduledChunks == 0
        lock.unlock()
        if idle {
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func clonePcmBuffer(_ buffer: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        let frames = buffer.frameLength
        guard frames > 0,
              let clone = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: frames)
        else { return nil }
        clone.frameLength = frames
        let srcList = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
        let dstList = UnsafeMutableAudioBufferListPointer(clone.mutableAudioBufferList)
        let count = min(srcList.count, dstList.count)
        for i in 0..<count {
            let byteCount = min(Int(srcList[i].mDataByteSize), Int(dstList[i].mDataByteSize))
            if byteCount > 0, let srcData = srcList[i].mData, let dstData = dstList[i].mData {
                memcpy(dstData, srcData, byteCount)
                dstList[i].mDataByteSize = UInt32(byteCount)
            }
        }
        return clone
    }

    private func resolveRecognizer() -> SFSpeechRecognizer? {
        lock.lock()
        let pinned = voiceLanguage
        lock.unlock()
        if pinned != "auto", let pinnedRec = SFSpeechRecognizer(locale: Locale(identifier: pinned)), pinnedRec.isAvailable {
            return pinnedRec
        }
        if let local = SFSpeechRecognizer(locale: Locale.current), local.isAvailable {
            return local
        }
        if let en = SFSpeechRecognizer(locale: Locale(identifier: "en-US")), en.isAvailable {
            return en
        }
        return SFSpeechRecognizer()
    }

    func startCapture() -> Bool {
        bargeIn(emitIdle: false)
        stopCaptureInternal(emitResult: false)

        if AVAudioApplication.shared.recordPermission == .undetermined {
            AVAudioApplication.requestRecordPermission { _ in }
            emitError("Microphone permission requested — approve access and try again.")
            return false
        }
        if AVAudioApplication.shared.recordPermission == .denied {
            emitError("Microphone access denied. Enable Seraph in iOS Settings -> Privacy & Security.")
            return false
        }
        if SFSpeechRecognizer.authorizationStatus() == .notDetermined {
            SFSpeechRecognizer.requestAuthorization { _ in }
        }

        var startupCommitted = false
        lock.lock()
        isStartingCapture = true
        lock.unlock()
        defer {
            if !startupCommitted {
                lock.lock()
                isStartingCapture = false
                lock.unlock()
                audioQueue.async { [weak self] in
                    self?.deactivateAudioSessionIfIdle()
                }
            }
        }

        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetoothHFP])
            try session.setActive(true)
        } catch {
            emitError("Failed configuring iOS audio session: \(error.localizedDescription)")
            return false
        }

        let engine = AVAudioEngine()
        let inputNode = engine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            emitError("Microphone input format unavailable")
            return false
        }

        lock.lock()
        captureGeneration &+= 1
        let gen = captureGeneration
        capturedSamples.removeAll(keepingCapacity: true)
        captureSampleRate = format.sampleRate
        lastPartialTranscript = ""
        pendingFallbackSamples = []
        pendingFallbackRate = format.sampleRate
        awaitingSpeechFinal = false
        didEmitFinalTranscript = false
        let vocab = vocabularyTerms
        lock.unlock()

        var useSpeech = false
        if SFSpeechRecognizer.authorizationStatus() == .authorized,
           let rec = resolveRecognizer(), rec.isAvailable {
            useSpeech = true
            let req = SFSpeechAudioBufferRecognitionRequest()
            req.shouldReportPartialResults = true
            req.contextualStrings = vocab
            if rec.supportsOnDeviceRecognition {
                req.requiresOnDeviceRecognition = true
            }
            let task = rec.recognitionTask(with: req) { [weak self] result, error in
                guard let self = self else { return }
                if let result = result {
                    let text = result.bestTranscription.formattedString.trimmingCharacters(in: .whitespacesAndNewlines)
                    var partial: String?
                    var finalText: String?
                    var wavData: Data?
                    self.lock.lock()
                    if self.captureGeneration == gen && !self.didEmitFinalTranscript {
                        if !text.isEmpty { self.lastPartialTranscript = text }
                        if result.isFinal {
                            self.awaitingSpeechFinal = false
                            self.didEmitFinalTranscript = true
                            self.recognitionTask = nil
                            self.speechRecognizer = nil
                            let chosen = !text.isEmpty ? text : self.lastPartialTranscript
                            self.lastPartialTranscript = ""
                            if !chosen.isEmpty {
                                finalText = chosen
                            } else if self.pendingFallbackSamples.count >= Int(self.pendingFallbackRate * 0.25) {
                                wavData = self.encodeWav(self.pendingFallbackSamples, rate: UInt32(self.pendingFallbackRate))
                            } else {
                                finalText = ""
                            }
                            self.pendingFallbackSamples = []
                        } else if !text.isEmpty {
                            partial = text
                        }
                    }
                    self.lock.unlock()
                    if let p = partial { self.emitTranscript(p, isFinal: false) }
                    else if let f = finalText { self.emitTranscript(f, isFinal: true) }
                    else if let w = wavData { self.emitAudioReady(w) }
                }
                if let error = error {
                    var finalText: String?
                    var wavData: Data?
                    var reportErr = false
                    self.lock.lock()
                    let active = (self.captureGeneration == gen)
                        && (self.isCapturing || self.awaitingSpeechFinal)
                        && !self.didEmitFinalTranscript
                    if self.captureGeneration == gen {
                        self.awaitingSpeechFinal = false
                        self.recognitionTask = nil
                        self.speechRecognizer = nil
                    }
                    if active {
                        self.didEmitFinalTranscript = true
                        let saved = self.lastPartialTranscript
                        self.lastPartialTranscript = ""
                        if !saved.isEmpty {
                            finalText = saved
                        } else if self.pendingFallbackSamples.count >= Int(self.pendingFallbackRate * 0.25) {
                            wavData = self.encodeWav(self.pendingFallbackSamples, rate: UInt32(self.pendingFallbackRate))
                        } else if Double(self.capturedSamples.count) >= self.captureSampleRate * 0.25 {
                            wavData = self.encodeWav(self.capturedSamples, rate: UInt32(self.captureSampleRate))
                        } else {
                            reportErr = true
                        }
                        self.pendingFallbackSamples = []
                    }
                    self.lock.unlock()
                    if let f = finalText { self.emitTranscript(f, isFinal: true) }
                    else if let w = wavData { self.emitAudioReady(w) }
                    else if reportErr { self.emitError("Speech error: \(error.localizedDescription)") }
                }
            }
            lock.lock()
            speechRecognizer = rec
            recognitionRequest = req
            recognitionTask = task
            lock.unlock()
        }

        let localSampleRate = format.sampleRate
        let maxSamples = max(16000 * 120, Int(localSampleRate) * 120)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buf, _ in
            guard let self = self else { return }
            let n = Int(buf.frameLength)
            guard n > 0 else { return }
            var copiedFloats: [Float]?
            if let ch = buf.floatChannelData?[0] {
                copiedFloats = Array(UnsafeBufferPointer(start: ch, count: n))
            }
            let clonedBuf = useSpeech ? self.clonePcmBuffer(buf) : nil
            self.tapQueue.async { [weak self] in
                guard let self = self else { return }
                if let floats = copiedFloats, !floats.isEmpty {
                    var rms: Float = 0.0
                    floats.withUnsafeBufferPointer { ptr in
                        if let base = ptr.baseAddress {
                            vDSP_rmsqv(base, 1, &rms, vDSP_Length(floats.count))
                        }
                    }
                    self.emitRms(min(1.0, rms * 6.0))
                    var pcm = [Int16]()
                    pcm.reserveCapacity(floats.count)
                    for sample in floats {
                        pcm.append(Int16(max(-1.0, min(1.0, sample)) * 32767.0))
                    }
                    self.lock.lock()
                    if self.captureGeneration == gen && self.capturedSamples.count < maxSamples {
                        let remaining = maxSamples - self.capturedSamples.count
                        self.capturedSamples.append(contentsOf: pcm.prefix(remaining))
                    }
                    self.lock.unlock()
                }
                if useSpeech, let cloned = clonedBuf {
                    self.lock.lock()
                    let req = (self.captureGeneration == gen) ? self.recognitionRequest : nil
                    self.lock.unlock()
                    req?.append(cloned)
                }
            }
        }

        do {
            engine.prepare()
            try engine.start()
            lock.lock()
            captureEngine = engine
            isCapturing = true
            isStartingCapture = false
            lock.unlock()
            startupCommitted = true
            return true
        } catch {
            inputNode.removeTap(onBus: 0)
            engine.stop()
            lock.lock()
            let failedTask = recognitionTask
            let failedReq = recognitionRequest
            recognitionTask = nil
            recognitionRequest = nil
            speechRecognizer = nil
            isCapturing = false
            capturedSamples = []
            lock.unlock()
            failedReq?.endAudio()
            failedTask?.cancel()
            emitError("Failed starting iOS microphone: \(error.localizedDescription)")
            return false
        }
    }

    func stopCapture() { stopCaptureInternal(emitResult: true) }
    func cancelCapture() { stopCaptureInternal(emitResult: false) }

    private func stopCaptureInternal(emitResult: Bool) {
        lock.lock()
        if !emitResult { captureGeneration &+= 1 }
        let gen = captureGeneration
        let engine = captureEngine
        let req = recognitionRequest
        let task = recognitionTask
        let rate = captureSampleRate
        let wasCapturing = isCapturing

        captureEngine = nil
        recognitionRequest = nil
        isCapturing = false
        if !emitResult {
            recognitionTask = nil
            speechRecognizer = nil
            awaitingSpeechFinal = false
            lastPartialTranscript = ""
            pendingFallbackSamples = []
            capturedSamples = []
        }
        lock.unlock()

        if let engine = engine {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            engine.reset()
        }
        tapQueue.sync {}

        var samples: [Int16] = []
        lock.lock()
        if emitResult {
            samples = capturedSamples
            capturedSamples = []
            if req != nil && !didEmitFinalTranscript {
                awaitingSpeechFinal = true
                pendingFallbackSamples = samples
                pendingFallbackRate = rate
            } else {
                lastPartialTranscript = ""
                pendingFallbackSamples = []
            }
        }
        lock.unlock()

        req?.endAudio()
        emitRms(0.0)
        if !emitResult {
            task?.cancel()
            audioQueue.async { [weak self] in
                self?.deactivateAudioSessionIfIdle()
            }
            return
        }
        if req != nil {
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 1.5) { [weak self] in
                guard let self = self else { return }
                self.lock.lock()
                let waiting = (self.captureGeneration == gen) && self.awaitingSpeechFinal && !self.didEmitFinalTranscript
                let orphan = waiting ? self.recognitionTask : nil
                let partial = waiting ? self.lastPartialTranscript : ""
                let fallback = waiting ? self.pendingFallbackSamples : []
                let fRate = self.pendingFallbackRate
                if waiting {
                    self.captureGeneration &+= 1
                    self.didEmitFinalTranscript = true
                    self.awaitingSpeechFinal = false
                    self.recognitionTask = nil
                    self.speechRecognizer = nil
                    self.lastPartialTranscript = ""
                    self.pendingFallbackSamples = []
                }
                self.lock.unlock()
                if waiting {
                    orphan?.finish()
                    if !partial.isEmpty { self.emitTranscript(partial, isFinal: true) }
                    else if fallback.count >= Int(fRate * 0.25) { self.emitAudioReady(self.encodeWav(fallback, rate: UInt32(fRate))) }
                    else { self.emitTranscript("", isFinal: true) }
                }
                self.audioQueue.async { [weak self] in
                    self?.deactivateAudioSessionIfIdle()
                }
            }
            return
        }
        audioQueue.async { [weak self] in
            self?.deactivateAudioSessionIfIdle()
        }
        guard wasCapturing else { return }
        if !samples.isEmpty {
            emitAudioReady(encodeWav(samples, rate: UInt32(rate)))
        } else {
            emitError("No speech audio was captured.")
        }
    }

    func playWav(_ wavData: Data) {
        lock.lock()
        let expectedGen = playbackGeneration
        lock.unlock()

        audioQueue.async { [weak self] in
            guard let self = self else { return }
            self.lock.lock()
            let activeBeforeRead = (self.playbackGeneration == expectedGen)
            self.lock.unlock()
            guard activeBeforeRead else { return }

            let url = FileManager.default.temporaryDirectory.appendingPathComponent("seraph-ios-\(UUID().uuidString).wav")
            defer { try? FileManager.default.removeItem(at: url) }
            do {
                try wavData.write(to: url, options: .completeFileProtection)
                let file = try AVAudioFile(forReading: url)
                guard file.length > 0 else { return }
                guard let buf = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)) else { return }
                try file.read(into: buf)
                try? FileManager.default.removeItem(at: url)

                self.lock.lock()
                guard self.playbackGeneration == expectedGen else {
                    self.lock.unlock()
                    return
                }
                self.lock.unlock()

                let session = AVAudioSession.sharedInstance()
                try session.setCategory(.playAndRecord, mode: .voiceChat, options: [.defaultToSpeaker, .allowBluetoothHFP])
                try session.setActive(true)

                self.lock.lock()
                guard self.playbackGeneration == expectedGen else {
                    self.lock.unlock()
                    return
                }
                if self.playbackEngine == nil { self.playbackEngine = AVAudioEngine() }
                if self.playerNode == nil {
                    let node = AVAudioPlayerNode()
                    self.playbackEngine?.attach(node)
                    self.playerNode = node
                }
                let engine = self.playbackEngine!
                let node = self.playerNode!
                let needsReconnect = (self.connectedFormat != buf.format)
                if needsReconnect {
                    self.connectedFormat = nil
                }
                self.lock.unlock()

                if needsReconnect {
                    if node.isPlaying { node.stop() }
                    if engine.isRunning { engine.stop() }
                    engine.disconnectNodeOutput(node)
                    engine.connect(node, to: engine.mainMixerNode, format: buf.format)
                }
                if !engine.isRunning {
                    engine.prepare()
                    try engine.start()
                }

                self.lock.lock()
                guard self.playbackGeneration == expectedGen else {
                    self.lock.unlock()
                    node.stop()
                    engine.stop()
                    self.deactivateAudioSessionIfIdle()
                    return
                }
                self.connectedFormat = buf.format
                self.scheduledChunks += 1
                let gen = self.playbackGeneration
                let cb = self.playbackCallback
                self.lock.unlock()

                cb?(true)
                node.scheduleBuffer(buf, completionCallbackType: .dataPlayedBack) { [weak self] _ in
                    guard let self = self else { return }
                    self.lock.lock()
                    var done = false
                    if self.playbackGeneration == gen && self.scheduledChunks > 0 {
                        self.scheduledChunks -= 1
                        done = (self.scheduledChunks == 0)
                    }
                    self.lock.unlock()
                    if done {
                        self.audioQueue.async { [weak self] in
                            guard let self = self else { return }
                            self.lock.lock()
                            guard self.playbackGeneration == gen && self.scheduledChunks == 0 else {
                                self.lock.unlock()
                                return
                            }
                            let doneNode = self.playerNode
                            let doneEngine = self.playbackEngine
                            let endCb = self.playbackCallback
                            self.lock.unlock()
                            doneNode?.stop()
                            doneEngine?.stop()
                            self.deactivateAudioSessionIfIdle()
                            endCb?(false)
                        }
                    }
                }
                if !node.isPlaying { node.play() }
            } catch {
                self.lock.lock()
                self.connectedFormat = nil
                self.lock.unlock()
                self.deactivateAudioSessionIfIdle()
                self.emitError("iOS playback failed: \(error.localizedDescription)")
            }
        }
    }

    func bargeIn(emitIdle: Bool = true) {
        lock.lock()
        playbackGeneration &+= 1
        scheduledChunks = 0
        lock.unlock()

        audioQueue.async { [weak self] in
            guard let self = self else { return }
            self.lock.lock()
            let node = self.playerNode
            let engine = self.playbackEngine
            let cb = emitIdle ? self.playbackCallback : nil
            self.lock.unlock()
            node?.stop()
            engine?.stop()
            self.deactivateAudioSessionIfIdle()
            cb?(false)
        }
    }

    func configureCallbacks(
        rms: SeraphIosRmsCallback?,
        transcript: SeraphIosTranscriptCallback?,
        audioReady: SeraphIosAudioReadyCallback?,
        error: SeraphIosVoiceErrorCallback?,
        playback: SeraphIosPlaybackCallback?,
        actionBtn: SeraphIosActionButtonCallback?
    ) {
        lock.lock()
        rmsCallback = rms
        transcriptCallback = transcript
        audioReadyCallback = audioReady
        errorCallback = error
        playbackCallback = playback
        actionButtonCallback = actionBtn
        lock.unlock()
    }

    private func emitRms(_ rms: Float) {
        let now = CFAbsoluteTimeGetCurrent()
        lock.lock()
        if now - lastRmsAt < 0.032 { lock.unlock(); return }
        lastRmsAt = now
        let cb = rmsCallback
        lock.unlock()
        cb?(rms)
    }

    private func emitTranscript(_ text: String, isFinal: Bool) {
        lock.lock(); let cb = transcriptCallback; lock.unlock()
        text.withCString { cb?($0, isFinal) }
    }

    private func emitAudioReady(_ wav: Data) {
        guard wav.count <= Int(Int32.max) else {
            emitError("Captured audio exceeds maximum frame size.")
            return
        }
        lock.lock(); let cb = audioReadyCallback; lock.unlock()
        wav.withUnsafeBytes { raw in
            if let base = raw.bindMemory(to: UInt8.self).baseAddress { cb?(base, Int32(wav.count)) }
        }
    }

    private func emitError(_ msg: String) {
        lock.lock(); let cb = errorCallback; lock.unlock()
        msg.withCString { cb?($0) }
    }

    func setVocabulary(_ jsonStr: String) {
        guard let data = jsonStr.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let terms = obj["terms"] as? [String] else { return }
        lock.lock(); vocabularyTerms = terms; lock.unlock()
    }

    private func encodeWav(_ samples: [Int16], rate: UInt32) -> Data {
        let dataBytes = UInt32(samples.count * 2)
        var d = Data(capacity: Int(44 + dataBytes))
        func u32(_ v: UInt32) { var le = v.littleEndian; withUnsafeBytes(of: &le) { d.append(contentsOf: $0) } }
        func u16(_ v: UInt16) { var le = v.littleEndian; withUnsafeBytes(of: &le) { d.append(contentsOf: $0) } }
        d.append("RIFF".data(using: .ascii)!); u32(36 + dataBytes)
        d.append("WAVE".data(using: .ascii)!); d.append("fmt ".data(using: .ascii)!)
        u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        d.append("data".data(using: .ascii)!); u32(dataBytes)
        samples.withUnsafeBytes { d.append(contentsOf: $0) }
        return d
    }
}

@available(iOS 16.0, *)
public struct StartSeraphVoiceIntent: AppIntent {
    public static var title: LocalizedStringResource = "Talk to Seraph"
    public static var description = IntentDescription("Open Seraph and start a voice turn immediately.")
    public static var openAppWhenRun: Bool = true

    public init() {}

    @MainActor
    public func perform() async throws -> some IntentResult {
        IosBridgeCore.shared.triggerActionVoiceFromShortcut()
        return .result()
    }
}

@available(iOS 16.0, *)
public struct SeraphAppShortcuts: AppShortcutsProvider {
    public static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: StartSeraphVoiceIntent(),
            phrases: ["Talk to \(.applicationName)", "Ask \(.applicationName)"],
            shortTitle: "Talk to Seraph",
            systemImageName: "waveform.circle.fill"
        )
    }
}

@_cdecl("seraph_ios_audio_configure")
public func seraph_ios_audio_configure(
    _ rms: SeraphIosRmsCallback?,
    _ transcript: SeraphIosTranscriptCallback?,
    _ audioReady: SeraphIosAudioReadyCallback?,
    _ error: SeraphIosVoiceErrorCallback?,
    _ playback: SeraphIosPlaybackCallback?,
    _ actionBtn: SeraphIosActionButtonCallback?
) {
    IosBridgeCore.shared.configureCallbacks(
        rms: rms,
        transcript: transcript,
        audioReady: audioReady,
        error: error,
        playback: playback,
        actionBtn: actionBtn
    )
}

@_cdecl("seraph_ios_consume_pending_action_voice")
public func seraph_ios_consume_pending_action_voice() -> Bool { IosBridgeCore.shared.consumePendingActionVoice() }
@_cdecl("seraph_ios_apple_speech_available")
public func seraph_ios_apple_speech_available() -> Bool { IosBridgeCore.shared.appleSpeechAvailable() }
@_cdecl("seraph_ios_audio_start_capture")
public func seraph_ios_audio_start_capture() -> Bool { IosBridgeCore.shared.startCapture() }
@_cdecl("seraph_ios_audio_stop_capture")
public func seraph_ios_audio_stop_capture() { IosBridgeCore.shared.stopCapture() }
@_cdecl("seraph_ios_audio_cancel_capture")
public func seraph_ios_audio_cancel_capture() { IosBridgeCore.shared.cancelCapture() }
@_cdecl("seraph_ios_audio_barge_in")
public func seraph_ios_audio_barge_in() { IosBridgeCore.shared.bargeIn() }

@_cdecl("seraph_ios_audio_play_wav")
public func seraph_ios_audio_play_wav(_ ptr: UnsafePointer<UInt8>?, _ len: Int32) {
    guard let p = ptr, len > 0 else { return }
    IosBridgeCore.shared.playWav(Data(bytes: p, count: Int(len)))
}

@_cdecl("seraph_ios_set_vocabulary_json")
public func seraph_ios_set_vocabulary_json(_ jsonPtr: UnsafePointer<CChar>?) {
    guard let p = jsonPtr else { return }
    IosBridgeCore.shared.setVocabulary(String(cString: p))
}

@_cdecl("seraph_ios_set_voice_language")
public func seraph_ios_set_voice_language(_ langPtr: UnsafePointer<CChar>?) {
    guard let p = langPtr else { return }
    IosBridgeCore.shared.setVoiceLanguage(String(cString: p))
}

/// Bit 0 = Tailscale interface up (100.64.0.0/10 or fd7a:115c:a1e0::/48), Bit 1 = other tunnel utun active.
@_cdecl("seraph_ios_probe_vpn_state")
public func seraph_ios_probe_vpn_state() -> Int32 {
    var ifaddr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return 0 }
    defer { freeifaddrs(ifaddr) }
    var tailscaleUp = false
    var otherUtun = false
    var cur: UnsafeMutablePointer<ifaddrs>? = first
    while let p = cur {
        defer { cur = p.pointee.ifa_next }
        guard let ifaName = p.pointee.ifa_name else { continue }
        let flags = Int32(p.pointee.ifa_flags)
        let name = String(cString: ifaName)
        guard (flags & IFF_UP) != 0, name.hasPrefix("utun"), let sa = p.pointee.ifa_addr else { continue }
        if sa.pointee.sa_family == UInt8(AF_INET) && Int(sa.pointee.sa_len) >= MemoryLayout<sockaddr_in>.size {
            let sin = sa.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee }
            let ip = UInt32(bigEndian: sin.sin_addr.s_addr)
            if (ip & 0xFFC0_0000) == 0x6440_0000 { tailscaleUp = true } else { otherUtun = true }
        } else if sa.pointee.sa_family == UInt8(AF_INET6) && Int(sa.pointee.sa_len) >= MemoryLayout<sockaddr_in6>.size {
            let sin6 = sa.withMemoryRebound(to: sockaddr_in6.self, capacity: 1) { $0.pointee }
            let b = withUnsafeBytes(of: sin6.sin6_addr) { Array($0) }
            if b.count >= 6 && b[0] == 0xFD && b[1] == 0x7A && b[2] == 0x11 && b[3] == 0x5C && b[4] == 0xA1 && b[5] == 0xE0 {
                tailscaleUp = true
            }
        }
    }
    return (tailscaleUp ? 1 : 0) | (otherUtun ? 2 : 0)
}

private final class ReminderResultBox {
    private let lock = NSLock()
    private var value = false

    func set(_ next: Bool) {
        lock.lock()
        value = next
        lock.unlock()
    }

    func get() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}

@_cdecl("seraph_ios_schedule_local_reminder")
public func seraph_ios_schedule_local_reminder(_ hour: Int32, _ minute: Int32, _ enabled: Bool) -> Bool {
    let center = UNUserNotificationCenter.current()
    let id = "quest.seraph.coach.daily"
    if !enabled {
        center.removePendingNotificationRequests(withIdentifiers: [id])
        return true
    }
    let sem = DispatchSemaphore(value: 0)
    let resultBox = ReminderResultBox()
    center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
        guard granted else {
            sem.signal()
            return
        }
        let content = UNMutableNotificationContent()
        content.title = "Seraph"
        content.body = "Time for your daily check-in."
        content.sound = .default
        var comps = DateComponents()
        comps.hour = Int(max(0, min(23, hour)))
        comps.minute = Int(max(0, min(59, minute)))
        let trigger = UNCalendarNotificationTrigger(dateMatching: comps, repeats: true)
        center.add(UNNotificationRequest(identifier: id, content: content, trigger: trigger)) { err in
            resultBox.set(err == nil)
            sem.signal()
        }
    }
    _ = sem.wait(timeout: .now() + 15.0)
    return resultBox.get()
}

/// Opt-in local 6-day SideStore re-sign reminder (`UNTimeIntervalNotificationTrigger`, zero APNs).
/// Pass `enabled = false` to cancel any pending reminder.
@_cdecl("seraph_ios_schedule_sidestore_expiry_reminder")
public func seraph_ios_schedule_sidestore_expiry_reminder(_ enabled: Bool) -> Bool {
    let center = UNUserNotificationCenter.current()
    let id = "quest.seraph.sidestore.expiry"
    if !enabled {
        center.removePendingNotificationRequests(withIdentifiers: [id])
        return true
    }
    let sem = DispatchSemaphore(value: 0)
    let resultBox = ReminderResultBox()
    center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
        guard granted else {
            sem.signal()
            return
        }
        let content = UNMutableNotificationContent()
        content.title = "Seraph"
        content.body = "SideStore signing expires soon — open SideStore to refresh Seraph."
        content.sound = .default
        let sixDaysSeconds: TimeInterval = 6 * 24 * 60 * 60
        let trigger = UNTimeIntervalNotificationTrigger(timeInterval: sixDaysSeconds, repeats: false)
        center.add(UNNotificationRequest(identifier: id, content: content, trigger: trigger)) { err in
            resultBox.set(err == nil)
            sem.signal()
        }
    }
    _ = sem.wait(timeout: .now() + 15.0)
    return resultBox.get()
}

@_cdecl("seraph_ios_keychain_save")
public func seraph_ios_keychain_save(_ valuePtr: UnsafePointer<CChar>?) -> Bool {
    guard let p = valuePtr, let data = String(cString: p).data(using: .utf8) else { return false }
    let baseQuery: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: keychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    var addQuery = baseQuery
    addQuery[kSecValueData as String] = data
    addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    let addStatus = SecItemAdd(addQuery as CFDictionary, nil)
    if addStatus == errSecSuccess {
        return true
    }
    if addStatus == errSecDuplicateItem {
        let updateAttrs: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        return SecItemUpdate(baseQuery as CFDictionary, updateAttrs as CFDictionary) == errSecSuccess
    }
    return false
}

@_cdecl("seraph_ios_keychain_load")
public func seraph_ios_keychain_load() -> UnsafeMutablePointer<CChar>? {
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: keychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        kSecReturnData as String: true,
        kSecMatchLimit as String: kSecMatchLimitOne,
    ]
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
          let data = item as? Data,
          let str = String(data: data, encoding: .utf8) else { return nil }
    return strdup(str)
}

@_cdecl("seraph_ios_keychain_free")
public func seraph_ios_keychain_free(_ ptr: UnsafeMutablePointer<CChar>?) {
    if let p = ptr { free(p) }
}

@_cdecl("seraph_ios_keychain_delete")
public func seraph_ios_keychain_delete() -> Bool {
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: keychainAccount,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
}

@_cdecl("seraph_ios_keychain_save_account")
public func seraph_ios_keychain_save_account(
    _ accountPtr: UnsafePointer<CChar>?,
    _ valuePtr: UnsafePointer<CChar>?
) -> Bool {
    guard let accPtr = accountPtr,
          let valPtr = valuePtr,
          let account = String(validatingUTF8: accPtr)?.trimmingCharacters(in: .whitespacesAndNewlines),
          !account.isEmpty,
          let data = String(cString: valPtr).data(using: .utf8) else { return false }
    let baseQuery: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    var addQuery = baseQuery
    addQuery[kSecValueData as String] = data
    addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    let addStatus = SecItemAdd(addQuery as CFDictionary, nil)
    if addStatus == errSecSuccess {
        return true
    }
    if addStatus == errSecDuplicateItem {
        let updateAttrs: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        return SecItemUpdate(baseQuery as CFDictionary, updateAttrs as CFDictionary) == errSecSuccess
    }
    return false
}

@_cdecl("seraph_ios_keychain_load_account")
public func seraph_ios_keychain_load_account(_ accountPtr: UnsafePointer<CChar>?) -> UnsafeMutablePointer<CChar>? {
    guard let accPtr = accountPtr,
          let account = String(validatingUTF8: accPtr)?.trimmingCharacters(in: .whitespacesAndNewlines),
          !account.isEmpty else { return nil }
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        kSecReturnData as String: kCFBooleanTrue as Any,
        kSecMatchLimit as String: kSecMatchLimitOne,
    ]
    var item: CFTypeRef?
    guard SecItemCopyMatching(query as CFDictionary, &item) == errSecSuccess,
          let data = item as? Data,
          let str = String(data: data, encoding: .utf8) else { return nil }
    return strdup(str)
}

@_cdecl("seraph_ios_keychain_delete_account")
public func seraph_ios_keychain_delete_account(_ accountPtr: UnsafePointer<CChar>?) -> Bool {
    guard let accPtr = accountPtr,
          let account = String(validatingUTF8: accPtr)?.trimmingCharacters(in: .whitespacesAndNewlines),
          !account.isEmpty else { return false }
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: account,
        kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
    ]
    let status = SecItemDelete(query as CFDictionary)
    return status == errSecSuccess || status == errSecItemNotFound
}

// MARK: - Slice 9: Permissions, Settings Deep Link, Pairing openURL & QR Scanner

public typealias SeraphIosOpenUrlCallback = @convention(c) (UnsafePointer<CChar>?) -> Void
public typealias SeraphIosQrResultCallback = @convention(c) (UnsafePointer<CChar>?) -> Void

private let iosLinkLock = NSLock()
private var iosOpenUrlCallback: SeraphIosOpenUrlCallback?
private var iosActiveQrController: SeraphQrScannerViewController?

/// kind: 0=microphone, 1=speech, 2=camera. Returns 0=not_determined, 1=granted, 2=denied, 3=restricted.
@_cdecl("seraph_ios_permission_status")
public func seraph_ios_permission_status(_ kind: Int32) -> Int32 {
    if kind == 0 {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: return 1
        case .denied: return 2
        case .undetermined: return 0
        @unknown default: return 0
        }
    }
    if kind == 1 {
        switch SFSpeechRecognizer.authorizationStatus() {
        case .authorized: return 1
        case .denied: return 2
        case .restricted: return 3
        case .notDetermined: return 0
        @unknown default: return 0
        }
    }
    if kind == 2 {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized: return 1
        case .denied: return 2
        case .restricted: return 3
        case .notDetermined: return 0
        @unknown default: return 0
        }
    }
    return 0
}

@_cdecl("seraph_ios_open_app_settings")
public func seraph_ios_open_app_settings() -> Bool {
    guard let url = URL(string: UIApplication.openSettingsURLString) else { return false }
    let openBlock = {
        UIApplication.shared.open(url, options: [:], completionHandler: nil)
    }
    if Thread.isMainThread {
        openBlock()
    } else {
        DispatchQueue.main.async(execute: openBlock)
    }
    return true
}

@_cdecl("seraph_ios_set_open_url_callback")
public func seraph_ios_set_open_url_callback(_ cb: SeraphIosOpenUrlCallback?) {
    iosLinkLock.lock()
    iosOpenUrlCallback = cb
    iosLinkLock.unlock()
}

private let maxPairingOpenUrlBytes = 4096

/// Strict check for `seraph://pair#<non-empty-fragment>` deep links before Rust confirmation.
public func isValidPairingOpenUrl(_ raw: String) -> Bool {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.utf8.count <= maxPairingOpenUrlBytes else { return false }
    guard let prefixRange = trimmed.range(of: "seraph://pair#", options: [.anchored, .caseInsensitive]) else {
        return false
    }
    let fragment = trimmed[prefixRange.upperBound...]
    guard !fragment.isEmpty else { return false }
    return !trimmed.unicodeScalars.contains { scalar in
        CharacterSet.whitespacesAndNewlines.contains(scalar)
            || scalar.value < 0x20
            || scalar.value == 0x7F
            || (0x80...0x9F).contains(scalar.value)
    }
}

/// Forward an incoming `URL` from `UIApplicationDelegate`/`UISceneDelegate` open-URL hooks.
public func forwardPairingOpenURL(_ url: URL) -> Bool {
    return url.absoluteString.withCString { seraph_ios_deliver_open_url($0) }
}

/// Validates that incoming URLs use `seraph://pair#<payload>` before forwarding to Rust for confirmation.
/// `build_ios_sidestore_ipa.sh` verifies the `seraph` URL scheme is present in the merged `Info.plist`.
/// External delivery from iOS calls `forwardPairingOpenURL(_:)` / `seraph_ios_deliver_open_url(_:)`
/// from the app/scene delegate; in-app QR scanning (`seraph_ios_scan_qr_code`) remains the primary flow.
@_cdecl("seraph_ios_deliver_open_url")
public func seraph_ios_deliver_open_url(_ urlPtr: UnsafePointer<CChar>?) -> Bool {
    guard let ptr = urlPtr,
          let raw = String(validatingUTF8: ptr)?.trimmingCharacters(in: .whitespacesAndNewlines),
          isValidPairingOpenUrl(raw) else {
        return false
    }
    iosLinkLock.lock()
    let cb = iosOpenUrlCallback
    iosLinkLock.unlock()
    guard let callback = cb else { return false }
    raw.withCString { callback($0) }
    return true
}

private final class SeraphQrScannerViewController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    private let session = AVCaptureSession()
    private let sessionQueue = DispatchQueue(label: "seraph.ios.qr.session")
    private let stateLock = NSLock()
    private var previewLayer: AVCaptureVideoPreviewLayer?
    private let completion: (String?) -> Void
    private var finished = false
    private var sessionPrepared = false

    init(completion: @escaping (String?) -> Void) {
        self.completion = completion
        super.init(nibName: nil, bundle: nil)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    private func isFinished() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return finished
    }

    /// Validates camera device, input, and metadata output BEFORE presenting the modal.
    func prepareCaptureSession() -> Bool {
        guard let device = AVCaptureDevice.default(for: .video),
              let input = try? AVCaptureDeviceInput(device: device),
              session.canAddInput(input) else {
            return false
        }
        session.addInput(input)

        let output = AVCaptureMetadataOutput()
        guard session.canAddOutput(output) else {
            return false
        }
        session.addOutput(output)
        output.setMetadataObjectsDelegate(self, queue: .main)
        output.metadataObjectTypes = [.qr]
        sessionPrepared = true
        return true
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .black

        if !sessionPrepared && !prepareCaptureSession() {
            finish(with: nil)
            return
        }

        let preview = AVCaptureVideoPreviewLayer(session: session)
        preview.videoGravity = .resizeAspectFill
        preview.frame = view.layer.bounds
        view.layer.addSublayer(preview)
        previewLayer = preview

        let cancelBtn = UIButton(type: .system)
        cancelBtn.setTitle("Cancel", for: .normal)
        cancelBtn.setTitleColor(.white, for: .normal)
        cancelBtn.backgroundColor = UIColor.black.withAlphaComponent(0.6)
        cancelBtn.layer.cornerRadius = 8
        cancelBtn.translatesAutoresizingMaskIntoConstraints = false
        cancelBtn.addTarget(self, action: #selector(handleCancel), for: .touchUpInside)
        view.addSubview(cancelBtn)
        NSLayoutConstraint.activate([
            cancelBtn.bottomAnchor.constraint(equalTo: view.safeAreaLayoutGuide.bottomAnchor, constant: -24),
            cancelBtn.centerXAnchor.constraint(equalTo: view.centerXAnchor),
            cancelBtn.widthAnchor.constraint(equalToConstant: 120),
            cancelBtn.heightAnchor.constraint(equalToConstant: 44),
        ])

        sessionQueue.async { [weak self] in
            guard let self = self, !self.isFinished() else { return }
            if !self.session.isRunning {
                self.session.startRunning()
            }
        }
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        previewLayer?.frame = view.layer.bounds
    }

    override func viewWillDisappear(_ animated: Bool) {
        super.viewWillDisappear(animated)
        stopSession()
    }

    @objc private func handleCancel() {
        finish(with: nil)
    }

    func metadataOutput(
        _ output: AVCaptureMetadataOutput,
        didOutput metadataObjects: [AVMetadataObject],
        from connection: AVCaptureConnection
    ) {
        guard let readable = metadataObjects.first as? AVMetadataMachineReadableCodeObject,
              let value = readable.stringValue?.trimmingCharacters(in: .whitespacesAndNewlines),
              !value.isEmpty else {
            return
        }
        finish(with: value)
    }

    private func stopSession() {
        let captureSession = session
        sessionQueue.async {
            if captureSession.isRunning {
                captureSession.stopRunning()
            }
        }
    }

    private func finish(with value: String?) {
        stateLock.lock()
        if finished {
            stateLock.unlock()
            return
        }
        finished = true
        stateLock.unlock()

        stopSession()
        let done = { [weak self] in
            guard let self = self else { return }
            if self.presentingViewController != nil {
                self.dismiss(animated: true) {
                    self.completion(value)
                }
            } else {
                self.completion(value)
            }
        }
        if Thread.isMainThread {
            done()
        } else {
            DispatchQueue.main.async(execute: done)
        }
    }
}

private func findTopViewController() -> UIViewController? {
    let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
    let root = scenes.flatMap { $0.windows }.first(where: { $0.isKeyWindow })?.rootViewController
    var top = root
    while let presented = top?.presentedViewController {
        top = presented
    }
    return top
}

@_cdecl("seraph_ios_scan_qr_code")
public func seraph_ios_scan_qr_code(_ callback: SeraphIosQrResultCallback?) {
    guard let cb = callback else { return }
    let launch = {
        guard let presenter = findTopViewController() else {
            cb(nil)
            return
        }
        let status = AVCaptureDevice.authorizationStatus(for: .video)
        let presentScanner = {
            if let existing = iosActiveQrController {
                existing.dismiss(animated: false, completion: nil)
                iosActiveQrController = nil
            }
            let scanner = SeraphQrScannerViewController { value in
                iosActiveQrController = nil
                if let val = value {
                    val.withCString { cb($0) }
                } else {
                    cb(nil)
                }
            }
            guard scanner.prepareCaptureSession() else {
                cb(nil)
                return
            }
            iosActiveQrController = scanner
            scanner.modalPresentationStyle = .fullScreen
            presenter.present(scanner, animated: true, completion: nil)
        }
        if status == .authorized {
            presentScanner()
        } else if status == .notDetermined {
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    if granted {
                        presentScanner()
                    } else {
                        cb(nil)
                    }
                }
            }
        } else {
            cb(nil)
        }
    }
    if Thread.isMainThread {
        launch()
    } else {
        DispatchQueue.main.async(execute: launch)
    }
}
