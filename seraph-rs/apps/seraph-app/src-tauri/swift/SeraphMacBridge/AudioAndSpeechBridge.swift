import AVFoundation
import AppKit
import Accelerate
import Darwin
import Foundation
import Speech

public typealias SeraphRmsCallback = @convention(c) (Float) -> Void
public typealias SeraphTranscriptCallback = @convention(c) (UnsafePointer<CChar>, Bool) -> Void
public typealias SeraphAudioReadyCallback = @convention(c) (UnsafePointer<UInt8>, Int32) -> Void
public typealias SeraphVoiceErrorCallback = @convention(c) (UnsafePointer<CChar>) -> Void
public typealias SeraphPlaybackCallback = @convention(c) (Bool) -> Void

private final class AudioSpeechBridge {
    static let shared = AudioSpeechBridge()

    private let lock = NSLock()
    private let audioQueue = DispatchQueue(label: "quest.seraph.desktop.audio")
    private let tapQueue = DispatchQueue(label: "quest.seraph.desktop.tap", qos: .userInteractive)
    private let transcribeQueue = DispatchQueue(label: "quest.seraph.desktop.transcribe", qos: .userInitiated)

    var rmsCallback: SeraphRmsCallback?
    var transcriptCallback: SeraphTranscriptCallback?
    var audioReadyCallback: SeraphAudioReadyCallback?
    var errorCallback: SeraphVoiceErrorCallback?
    var playbackCallback: SeraphPlaybackCallback?

    private var captureEngine: AVAudioEngine?
    private var capturedSamples: [Int16] = []
    private var captureSampleRate: Double = 16000.0
    private var speechRecognizer: SFSpeechRecognizer?
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var vocabularyTerms: [String] = []
    private var voiceLanguage: String = "auto"
    private var activeSttMode: String = "whisperkit_ane"
    private var lastRmsDispatch: CFAbsoluteTime = 0
    private var isCapturing = false
    private var awaitingSpeechFinal = false
    private var didEmitFinalTranscript = false
    private var lastPartialTranscript: String = ""
    private var pendingFallbackSamples: [Int16] = []
    private var pendingFallbackRate: Double = 16000.0
    private var captureGeneration: UInt64 = 0

    private var playbackEngine: AVAudioEngine?
    private var playerNode: AVAudioPlayerNode?
    private var connectedFormat: AVAudioFormat?
    private var playbackGeneration: UInt64 = 0
    private var scheduledChunks: Int = 0

    func configureCallbacks(
        rms: SeraphRmsCallback?,
        transcript: SeraphTranscriptCallback?,
        audioReady: SeraphAudioReadyCallback?,
        error: SeraphVoiceErrorCallback?,
        playback: SeraphPlaybackCallback?
    ) {
        lock.lock()
        rmsCallback = rms
        transcriptCallback = transcript
        audioReadyCallback = audioReady
        errorCallback = error
        playbackCallback = playback
        lock.unlock()
    }

    func setVocabulary(_ jsonStr: String) {
        guard let data = jsonStr.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let terms = obj["terms"] as? [String]
        else { return }
        lock.lock()
        vocabularyTerms = terms
        lock.unlock()
    }

    func whisperkitBinaryPath() -> String? {
        if let envBin = ProcessInfo.processInfo.environment["SERAPH_WHISPERKIT_BIN"],
           FileManager.default.isExecutableFile(atPath: envBin) {
            return envBin
        }
        for candidate in ["/opt/homebrew/bin/whisperkit-cli", "/usr/local/bin/whisperkit-cli"] {
            if FileManager.default.isExecutableFile(atPath: candidate) {
                return candidate
            }
        }
        return nil
    }

    func setVoiceLanguage(_ lang: String) {
        let cleaned = lang.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        lock.lock()
        voiceLanguage = cleaned.isEmpty ? "auto" : cleaned
        lock.unlock()
    }

    private func resolveSpeechRecognizer() -> SFSpeechRecognizer? {
        lock.lock()
        let pinned = voiceLanguage
        lock.unlock()
        if pinned != "auto", let pinnedRec = SFSpeechRecognizer(locale: Locale(identifier: pinned)), pinnedRec.isAvailable {
            return pinnedRec
        }
        if let current = SFSpeechRecognizer(locale: Locale.current), current.isAvailable {
            return current
        }
        if let enUs = SFSpeechRecognizer(locale: Locale(identifier: "en-US")), enUs.isAvailable {
            return enUs
        }
        return SFSpeechRecognizer()
    }

    func appleSpeechAvailable() -> Bool {
        guard let rec = resolveSpeechRecognizer() else { return false }
        return rec.isAvailable
    }

    func requestPermissionsIfNeeded(wantSpeech: Bool) {
        let needMic = AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined
        let needSpeech = wantSpeech && SFSpeechRecognizer.authorizationStatus() == .notDetermined
        guard needMic || needSpeech else {
            return
        }
        DispatchQueue.main.async {
            NSApp.activate(ignoringOtherApps: true)
            if needMic {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
            }
            if needSpeech {
                SFSpeechRecognizer.requestAuthorization { _ in }
            }
        }
    }

    private func emitError(_ message: String) {
        lock.lock()
        let cb = errorCallback
        lock.unlock()
        message.withCString { ptr in
            cb?(ptr)
        }
    }

    private func emitTranscript(_ text: String, isFinal: Bool) {
        lock.lock()
        let cb = transcriptCallback
        lock.unlock()
        text.withCString { ptr in
            cb?(ptr, isFinal)
        }
    }

    private func emitRms(_ rms: Float) {
        let now = CFAbsoluteTimeGetCurrent()
        lock.lock()
        if now - lastRmsDispatch < 0.032 {
            lock.unlock()
            return
        }
        lastRmsDispatch = now
        let cb = rmsCallback
        lock.unlock()
        cb?(min(1.0, max(0.0, rms)))
    }

    func startCapture(sttMode: String) -> Bool {
        bargeIn()
        stopCaptureInternal(emitResult: false)

        let wantSpeech = sttMode == "apple_speech_on_device"
            || (sttMode == "whisperkit_ane" && whisperkitBinaryPath() == nil)
        requestPermissionsIfNeeded(wantSpeech: wantSpeech)

        let micStatus = AVCaptureDevice.authorizationStatus(for: .audio)
        if micStatus == .denied || micStatus == .restricted {
            emitError("Microphone access denied. Enable Seraph in System Settings → Privacy & Security → Microphone.")
            return false
        }
        if micStatus == .notDetermined {
            emitError("Microphone permission requested — approve access in the macOS prompt and try again.")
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
        activeSttMode = sttMode
        capturedSamples.removeAll(keepingCapacity: true)
        captureSampleRate = format.sampleRate
        awaitingSpeechFinal = false
        didEmitFinalTranscript = false
        lastPartialTranscript = ""
        pendingFallbackSamples = []
        pendingFallbackRate = format.sampleRate
        let vocab = vocabularyTerms
        lock.unlock()

        var useAppleSpeech = false
        var localReq: SFSpeechAudioBufferRecognitionRequest?
        if wantSpeech {
            if SFSpeechRecognizer.authorizationStatus() == .authorized,
               let rec = resolveSpeechRecognizer(),
               rec.isAvailable {
                useAppleSpeech = true
                let req = SFSpeechAudioBufferRecognitionRequest()
                req.shouldReportPartialResults = true
                req.contextualStrings = vocab
                if rec.supportsOnDeviceRecognition {
                    req.requiresOnDeviceRecognition = true
                }
                localReq = req
                let task = rec.recognitionTask(with: req) { [weak self] result, error in
                    guard let self = self else { return }

                    if let result = result {
                        let text = result.bestTranscription.formattedString
                            .trimmingCharacters(in: .whitespacesAndNewlines)
                        var emitPartialText: String?
                        var emitFinalText: String?
                        var fallbackWav: Data?

                        self.lock.lock()
                        let isCurrent = (self.captureGeneration == gen)
                        let alreadyFinal = self.didEmitFinalTranscript
                        if isCurrent && !alreadyFinal {
                            if !text.isEmpty {
                                self.lastPartialTranscript = text
                            }
                            if result.isFinal {
                                self.awaitingSpeechFinal = false
                                self.didEmitFinalTranscript = true
                                self.recognitionTask = nil
                                self.speechRecognizer = nil
                                let chosen = !text.isEmpty ? text : self.lastPartialTranscript
                                self.lastPartialTranscript = ""
                                if !chosen.isEmpty {
                                    emitFinalText = chosen
                                } else if self.pendingFallbackSamples.count >= Int(self.pendingFallbackRate * 0.25) {
                                    fallbackWav = self.encodePcm16MonoWav(
                                        samples: self.pendingFallbackSamples,
                                        sampleRate: UInt32(self.pendingFallbackRate)
                                    )
                                } else {
                                    emitFinalText = ""
                                }
                                self.pendingFallbackSamples = []
                            } else if !text.isEmpty {
                                emitPartialText = text
                            }
                        }
                        self.lock.unlock()

                        if let partial = emitPartialText {
                            self.emitTranscript(partial, isFinal: false)
                        } else if let finalText = emitFinalText {
                            self.emitTranscript(finalText, isFinal: true)
                        } else if let wav = fallbackWav {
                            self.emitAudioReady(wav)
                        }
                    }
                    if let error = error {
                        var emitFinalText: String?
                        var fallbackWav: Data?
                        var shouldReportErr = false

                        self.lock.lock()
                        let isCurrent = (self.captureGeneration == gen)
                        let shouldHandle = isCurrent
                            && (self.isCapturing || self.awaitingSpeechFinal)
                            && !self.didEmitFinalTranscript
                        if isCurrent {
                            self.awaitingSpeechFinal = false
                            self.recognitionTask = nil
                            self.speechRecognizer = nil
                        }
                        if shouldHandle {
                            self.didEmitFinalTranscript = true
                            let savedPartial = self.lastPartialTranscript
                            self.lastPartialTranscript = ""
                            if !savedPartial.isEmpty {
                                emitFinalText = savedPartial
                            } else if self.pendingFallbackSamples.count >= Int(self.pendingFallbackRate * 0.25) {
                                fallbackWav = self.encodePcm16MonoWav(
                                    samples: self.pendingFallbackSamples,
                                    sampleRate: UInt32(self.pendingFallbackRate)
                                )
                            } else if Double(self.capturedSamples.count) >= self.captureSampleRate * 0.25 {
                                fallbackWav = self.encodePcm16MonoWav(
                                    samples: self.capturedSamples,
                                    sampleRate: UInt32(self.captureSampleRate)
                                )
                            } else {
                                shouldReportErr = true
                            }
                            self.pendingFallbackSamples = []
                        }
                        self.lock.unlock()

                        if let finalText = emitFinalText {
                            self.emitTranscript(finalText, isFinal: true)
                        } else if let wav = fallbackWav {
                            self.emitAudioReady(wav)
                        } else if shouldReportErr {
                            self.emitError("Speech recognition error: \(error.localizedDescription)")
                        }
                    }
                }
                lock.lock()
                speechRecognizer = rec
                recognitionRequest = req
                recognitionTask = task
                lock.unlock()
            }
        }

        let localSampleRate = format.sampleRate
        let maxCapturedSamples = max(16000 * 120, Int(localSampleRate) * 120)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            guard let self = self else { return }
            let count = Int(buffer.frameLength)
            guard count > 0 else { return }
            var copiedFloats: [Float]?
            if let floatData = buffer.floatChannelData?[0] {
                copiedFloats = Array(UnsafeBufferPointer(start: floatData, count: count))
            }
            let clonedBuf = useAppleSpeech ? self.clonePcmBuffer(buffer) : nil
            self.tapQueue.async { [weak self] in
                guard let self = self else { return }
                if let samples = copiedFloats, !samples.isEmpty {
                    var rms: Float = 0.0
                    samples.withUnsafeBufferPointer { ptr in
                        if let base = ptr.baseAddress {
                            vDSP_rmsqv(base, 1, &rms, vDSP_Length(samples.count))
                        }
                    }
                    self.emitRms(min(1.0, rms * 6.0))

                    var pcm = [Int16]()
                    pcm.reserveCapacity(samples.count)
                    for sample in samples {
                        let clamped = max(-1.0, min(1.0, sample))
                        pcm.append(Int16(clamped * 32767.0))
                    }
                    self.lock.lock()
                    if self.captureGeneration == gen && self.capturedSamples.count < maxCapturedSamples {
                        let remaining = maxCapturedSamples - self.capturedSamples.count
                        self.capturedSamples.append(contentsOf: pcm.prefix(remaining))
                    }
                    self.lock.unlock()
                }
                if let req = localReq, let cloned = clonedBuf {
                    self.lock.lock()
                    let active = (self.captureGeneration == gen) && (self.recognitionRequest === req)
                    self.lock.unlock()
                    if active {
                        req.append(cloned)
                    }
                }
            }
        }

        do {
            engine.prepare()
            try engine.start()
            lock.lock()
            captureEngine = engine
            isCapturing = true
            lock.unlock()
            return true
        } catch {
            inputNode.removeTap(onBus: 0)
            engine.stop()
            lock.lock()
            let failedTask = recognitionTask
            recognitionRequest = nil
            recognitionTask = nil
            speechRecognizer = nil
            awaitingSpeechFinal = false
            lock.unlock()
            failedTask?.cancel()
            emitError("Failed starting microphone: \(error.localizedDescription)")
            return false
        }
    }

    func stopCapture() {
        stopCaptureInternal(emitResult: true)
    }

    func cancelCapture() {
        stopCaptureInternal(emitResult: false)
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

    private func stopCaptureInternal(emitResult: Bool) {
        lock.lock()
        if !emitResult {
            captureGeneration &+= 1
        }
        let gen = captureGeneration
        let engine = captureEngine
        let req = recognitionRequest
        let task = recognitionTask
        let rate = captureSampleRate
        let mode = activeSttMode
        let vocab = vocabularyTerms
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
        // Drain any pending tapQueue work before reading/clearing capturedSamples.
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
        if !emitResult {
            task?.cancel()
        } else if req != nil {
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 1.5) { [weak self] in
                guard let self = self else { return }
                self.lock.lock()
                let stillWaiting = (self.captureGeneration == gen) && self.awaitingSpeechFinal && !self.didEmitFinalTranscript
                let orphanTask = stillWaiting ? self.recognitionTask : nil
                let savedPartial = stillWaiting ? self.lastPartialTranscript : ""
                let fallbackSamples = stillWaiting ? self.pendingFallbackSamples : []
                let fallbackRate = self.pendingFallbackRate
                let fallbackLang = self.voiceLanguage
                if stillWaiting {
                    self.captureGeneration &+= 1
                    self.didEmitFinalTranscript = true
                    self.awaitingSpeechFinal = false
                    self.recognitionTask = nil
                    self.speechRecognizer = nil
                    self.lastPartialTranscript = ""
                    self.pendingFallbackSamples = []
                }
                self.lock.unlock()
                if stillWaiting {
                    orphanTask?.finish()
                    if !savedPartial.isEmpty {
                        self.emitTranscript(savedPartial, isFinal: true)
                    } else if fallbackSamples.count >= Int(fallbackRate * 0.25) {
                        let wav = self.encodePcm16MonoWav(samples: fallbackSamples, sampleRate: UInt32(fallbackRate))
                        if mode == "whisperkit_ane", let binPath = self.whisperkitBinaryPath() {
                            self.transcribeQueue.async { [weak self] in
                                if let transcript = self?.runWhisperKitCli(binPath: binPath, wavData: wav, terms: vocab, language: fallbackLang),
                                   !transcript.isEmpty {
                                    self?.emitTranscript(transcript, isFinal: true)
                                } else {
                                    self?.emitAudioReady(wav)
                                }
                            }
                        } else {
                            self.emitAudioReady(wav)
                        }
                    } else {
                        self.emitTranscript("", isFinal: true)
                    }
                }
            }
        }
        emitRms(0.0)

        guard emitResult && wasCapturing else { return }

        if req == nil && !samples.isEmpty {
            let wav = encodePcm16MonoWav(samples: samples, sampleRate: UInt32(rate))
            lock.lock()
            let pinnedLang = voiceLanguage
            lock.unlock()
            if mode == "whisperkit_ane", let binPath = whisperkitBinaryPath() {
                transcribeQueue.async { [weak self] in
                    if let transcript = self?.runWhisperKitCli(binPath: binPath, wavData: wav, terms: vocab, language: pinnedLang),
                       !transcript.isEmpty {
                        self?.emitTranscript(transcript, isFinal: true)
                    } else {
                        self?.emitAudioReady(wav)
                    }
                }
                return
            }
            emitAudioReady(wav)
        } else if req == nil {
            emitError("No speech audio was captured.")
        }
    }

    private func emitAudioReady(_ wav: Data) {
        lock.lock()
        let cb = audioReadyCallback
        lock.unlock()
        wav.withUnsafeBytes { rawBuf in
            if let base = rawBuf.bindMemory(to: UInt8.self).baseAddress {
                cb?(base, Int32(wav.count))
            }
        }
    }

    private func writePrivateTempFile(data: Data, url: URL) throws {
        let fd = open(url.path, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0o600)
        guard fd >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        var succeeded = false
        defer {
            close(fd)
            if !succeeded {
                unlink(url.path)
            }
        }
        try data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return }
            var offset = 0
            while offset < rawBuf.count {
                let written = write(fd, base.advanced(by: offset), rawBuf.count - offset)
                if written < 0 {
                    if errno == EINTR { continue }
                    throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
                }
                offset += written
            }
        }
        succeeded = true
    }

    private func runWhisperKitCli(binPath: String, wavData: Data, terms: [String], language: String) -> String? {
        let tmpUrl = FileManager.default.temporaryDirectory
            .appendingPathComponent("seraph-wk-\(UUID().uuidString.lowercased()).wav")
        defer { try? FileManager.default.removeItem(at: tmpUrl) }
        let stdout = Pipe()
        let stderr = Pipe()
        let closeLock = NSLock()
        var pipesClosed = false
        let closeReadPipes = {
            closeLock.lock()
            defer { closeLock.unlock() }
            guard !pipesClosed else { return }
            pipesClosed = true
            stdout.fileHandleForReading.closeFile()
            stderr.fileHandleForReading.closeFile()
        }
        defer {
            closeReadPipes()
        }
        do {
            try writePrivateTempFile(data: wavData, url: tmpUrl)
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: binPath)
            var args = ["transcribe", "--audio-path", tmpUrl.path]
            if language != "auto" && !language.isEmpty {
                args.append(contentsOf: ["--language", language])
            }
            if !terms.isEmpty {
                args.append(contentsOf: ["--prompt", terms.joined(separator: ", ")])
            }
            proc.arguments = args
            proc.standardOutput = stdout
            proc.standardError = stderr

            let stateLock = NSLock()
            var timedOut = false
            var processExited = false
            let exitSem = DispatchSemaphore(value: 0)
            proc.terminationHandler = { _ in
                stateLock.lock()
                processExited = true
                stateLock.unlock()
                exitSem.signal()
            }

            try proc.run()

            let pid = proc.processIdentifier
            let killItem = DispatchWorkItem {
                stateLock.lock()
                let exited = processExited
                stateLock.unlock()
                if !exited && pid > 0 {
                    _ = Darwin.kill(pid, SIGKILL)
                    closeReadPipes()
                }
            }
            let timeoutItem = DispatchWorkItem { [weak proc] in
                stateLock.lock()
                let exited = processExited
                if !exited {
                    timedOut = true
                }
                stateLock.unlock()
                guard !exited else { return }
                proc?.terminate()
                DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 2.0, execute: killItem)
            }
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 45.0, execute: timeoutItem)

            let maxStdoutBytes = 1024 * 1024
            var outData = Data()
            let ioGroup = DispatchGroup()
            ioGroup.enter()
            DispatchQueue.global(qos: .utility).async {
                defer { ioGroup.leave() }
                while true {
                    guard let chunk = try? stderr.fileHandleForReading.read(upToCount: 65536), !chunk.isEmpty else {
                        break
                    }
                }
            }
            ioGroup.enter()
            DispatchQueue.global(qos: .utility).async {
                defer { ioGroup.leave() }
                while true {
                    guard let chunk = try? stdout.fileHandleForReading.read(upToCount: 65536), !chunk.isEmpty else {
                        break
                    }
                    stateLock.lock()
                    if outData.count < maxStdoutBytes {
                        let remaining = maxStdoutBytes - outData.count
                        outData.append(chunk.prefix(remaining))
                    }
                    stateLock.unlock()
                }
            }

            let waitResult = exitSem.wait(timeout: .now() + 48.0)
            timeoutItem.cancel()
            killItem.cancel()
            if waitResult == .timedOut {
                closeReadPipes()
            }
            let ioResult = ioGroup.wait(timeout: .now() + 1.0)
            closeReadPipes()

            stateLock.lock()
            let didTimeout = timedOut || waitResult == .timedOut || ioResult == .timedOut
            let snapshotData = outData
            stateLock.unlock()
            guard !didTimeout, proc.terminationStatus == 0 else { return nil }
            return String(data: snapshotData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
        } catch {
            return nil
        }
    }

    private func encodePcm16MonoWav(samples: [Int16], sampleRate: UInt32) -> Data {
        let dataBytes = UInt32(samples.count * 2)
        let riffSize = 36 + dataBytes
        let byteRate = sampleRate * 2
        var data = Data(capacity: Int(44 + dataBytes))
        func appendLE32(_ v: UInt32) {
            var le = v.littleEndian
            withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
        }
        func appendLE16(_ v: UInt16) {
            var le = v.littleEndian
            withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
        }
        data.append("RIFF".data(using: .ascii)!)
        appendLE32(riffSize)
        data.append("WAVE".data(using: .ascii)!)
        data.append("fmt ".data(using: .ascii)!)
        appendLE32(16)
        appendLE16(1)
        appendLE16(1)
        appendLE32(sampleRate)
        appendLE32(byteRate)
        appendLE16(2)
        appendLE16(16)
        data.append("data".data(using: .ascii)!)
        appendLE32(dataBytes)
        samples.withUnsafeBytes { raw in
            data.append(contentsOf: raw)
        }
        return data
    }

    func playWavBytes(_ wavData: Data) {
        lock.lock()
        let expectedGen = playbackGeneration
        lock.unlock()
        audioQueue.async { [weak self] in
            guard let self = self else { return }
            self.lock.lock()
            let activeBeforeRead = (self.playbackGeneration == expectedGen)
            self.lock.unlock()
            guard activeBeforeRead else { return }

            let tmpUrl = FileManager.default.temporaryDirectory
                .appendingPathComponent("seraph-tts-\(UUID().uuidString.lowercased()).wav")
            defer { try? FileManager.default.removeItem(at: tmpUrl) }
            do {
                try writePrivateTempFile(data: wavData, url: tmpUrl)
                let file = try AVAudioFile(forReading: tmpUrl)
                guard file.length > 0 else { return }
                guard let buffer = AVAudioPCMBuffer(
                    pcmFormat: file.processingFormat,
                    frameCapacity: AVAudioFrameCount(file.length)
                ) else { return }
                try file.read(into: buffer)

                self.lock.lock()
                guard self.playbackGeneration == expectedGen else {
                    self.lock.unlock()
                    return
                }
                self.lock.unlock()

                let engine = self.playbackEngine ?? AVAudioEngine()
                let player = self.playerNode ?? AVAudioPlayerNode()
                if player.engine == nil {
                    engine.attach(player)
                }
                if self.playbackEngine !== engine || self.connectedFormat != buffer.format {
                    if player.isPlaying {
                        player.stop()
                    }
                    if engine.isRunning {
                        engine.stop()
                    }
                    engine.disconnectNodeOutput(player)
                    engine.connect(player, to: engine.mainMixerNode, format: buffer.format)
                    self.connectedFormat = nil
                }
                if !engine.isRunning {
                    engine.prepare()
                    try engine.start()
                }
                self.playbackEngine = engine
                self.playerNode = player
                self.connectedFormat = buffer.format

                self.lock.lock()
                guard self.playbackGeneration == expectedGen else {
                    self.lock.unlock()
                    return
                }
                self.scheduledChunks += 1
                let gen = self.playbackGeneration
                let cb = self.playbackCallback
                self.lock.unlock()

                if !player.isPlaying {
                    player.play()
                    cb?(true)
                }

                if let floatData = buffer.floatChannelData?[0] {
                    var rms: Float = 0.0
                    vDSP_rmsqv(floatData, 1, &rms, vDSP_Length(buffer.frameLength))
                    self.emitRms(min(1.0, rms * 4.0))
                }

                player.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak self] _ in
                    self?.audioQueue.async {
                        guard let self = self else { return }
                        self.lock.lock()
                        guard gen == self.playbackGeneration else {
                            self.lock.unlock()
                            return
                        }
                        self.scheduledChunks = max(0, self.scheduledChunks - 1)
                        let finished = self.scheduledChunks == 0
                        let cbDone = self.playbackCallback
                        self.lock.unlock()
                        if finished {
                            self.playerNode?.stop()
                            self.playbackEngine?.stop()
                            self.emitRms(0.0)
                            cbDone?(false)
                        }
                    }
                }
            } catch {
                self.connectedFormat = nil
                self.emitError("Audio playback failed: \(error.localizedDescription)")
            }
        }
    }

    func bargeIn() {
        stopCaptureInternal(emitResult: false)
        audioQueue.async { [weak self] in
            guard let self = self else { return }
            self.lock.lock()
            self.playbackGeneration &+= 1
            let wasPlaying = (self.scheduledChunks > 0) || (self.playerNode?.isPlaying == true)
            self.scheduledChunks = 0
            let cb = self.playbackCallback
            self.lock.unlock()
            self.playerNode?.stop()
            self.playbackEngine?.stop()
            if wasPlaying {
                self.emitRms(0.0)
                cb?(false)
            }
        }
    }
}

@_cdecl("seraph_mac_audio_configure")
public func seraph_mac_audio_configure(
    _ rms: SeraphRmsCallback?,
    _ transcript: SeraphTranscriptCallback?,
    _ audioReady: SeraphAudioReadyCallback?,
    _ error: SeraphVoiceErrorCallback?,
    _ playback: SeraphPlaybackCallback?
) {
    AudioSpeechBridge.shared.configureCallbacks(
        rms: rms,
        transcript: transcript,
        audioReady: audioReady,
        error: error,
        playback: playback
    )
}

@_cdecl("seraph_mac_set_vocabulary_json")
public func seraph_mac_set_vocabulary_json(_ jsonPtr: UnsafePointer<CChar>?) {
    guard let ptr = jsonPtr else { return }
    AudioSpeechBridge.shared.setVocabulary(String(cString: ptr))
}

@_cdecl("seraph_mac_set_voice_language")
public func seraph_mac_set_voice_language(_ langPtr: UnsafePointer<CChar>?) {
    guard let ptr = langPtr else { return }
    AudioSpeechBridge.shared.setVoiceLanguage(String(cString: ptr))
}

@_cdecl("seraph_mac_whisperkit_available")
public func seraph_mac_whisperkit_available() -> Bool {
    return AudioSpeechBridge.shared.whisperkitBinaryPath() != nil
}

@_cdecl("seraph_mac_apple_speech_available")
public func seraph_mac_apple_speech_available() -> Bool {
    return AudioSpeechBridge.shared.appleSpeechAvailable()
}

@_cdecl("seraph_mac_audio_start_capture")
public func seraph_mac_audio_start_capture(_ sttModePtr: UnsafePointer<CChar>?) -> Bool {
    let mode = sttModePtr.map { String(cString: $0) } ?? "whisperkit_ane"
    return AudioSpeechBridge.shared.startCapture(sttMode: mode)
}

@_cdecl("seraph_mac_audio_stop_capture")
public func seraph_mac_audio_stop_capture() {
    AudioSpeechBridge.shared.stopCapture()
}

@_cdecl("seraph_mac_audio_cancel_capture")
public func seraph_mac_audio_cancel_capture() {
    AudioSpeechBridge.shared.cancelCapture()
}

@_cdecl("seraph_mac_audio_play_wav")
public func seraph_mac_audio_play_wav(_ ptr: UnsafePointer<UInt8>?, _ len: Int32) {
    guard let ptr = ptr, len > 0 else { return }
    let data = Data(bytes: ptr, count: Int(len))
    AudioSpeechBridge.shared.playWavBytes(data)
}

@_cdecl("seraph_mac_audio_barge_in")
public func seraph_mac_audio_barge_in() {
    AudioSpeechBridge.shared.bargeIn()
}

/// Returns permission status code: 0=not_determined, 1=granted, 2=denied, 3=restricted.
/// kind: 0=microphone, 1=speech.
@_cdecl("seraph_mac_permission_status")
public func seraph_mac_permission_status(_ kind: Int32) -> Int32 {
    if kind == 0 {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: return 1
        case .denied: return 2
        case .restricted: return 3
        case .notDetermined: return 0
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
    return 0
}

/// Open hardcoded macOS System Settings Privacy panes only (never untrusted URLs).
/// paneId: 0=microphone, 1=speech, 2=camera, 3=accessibility, 4=notifications, 5=general.
@_cdecl("seraph_mac_open_system_settings")
public func seraph_mac_open_system_settings(_ paneId: Int32) -> Bool {
    let urlString: String
    switch paneId {
    case 0:
        urlString = "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
    case 1:
        urlString = "x-apple.systempreferences:com.apple.preference.security?Privacy_SpeechRecognition"
    case 2:
        urlString = "x-apple.systempreferences:com.apple.preference.security?Privacy_Camera"
    case 3:
        urlString = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    case 4:
        urlString = "x-apple.systempreferences:com.apple.preference.notifications"
    default:
        urlString = "x-apple.systempreferences:com.apple.preference.security"
    }
    guard let url = URL(string: urlString) else { return false }
    if Thread.isMainThread {
        return NSWorkspace.shared.open(url)
    }
    var opened = false
    DispatchQueue.main.sync {
        opened = NSWorkspace.shared.open(url)
    }
    return opened
}
