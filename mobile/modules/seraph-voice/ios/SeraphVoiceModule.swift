import AVFoundation
import ExpoModulesCore
import Foundation
import Speech

public final class SeraphVoiceModule: Module {
  private let captureLock = NSLock()
  private let audioQueue = DispatchQueue(label: "quest.seraph.voice.audio")

  private var captureEngine: AVAudioEngine?
  private var speechRecognizer: SFSpeechRecognizer?
  private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
  private var recognitionTask: SFSpeechRecognitionTask?
  private var isStoppingListening = false
  private var audioRecorder: AVAudioRecorder?
  private var recordingFileURL: URL?

  private var playbackEngine: AVAudioEngine?
  private var playerNode: AVAudioPlayerNode?
  private var connectedFormat: AVAudioFormat?
  private var playbackGeneration: UInt64 = 0
  private var scheduledChunkCount: Int = 0
  private var sessionConfigured = false
  private var interruptionObserver: NSObjectProtocol?
  private var routeChangeObserver: NSObjectProtocol?

  public func definition() -> ModuleDefinition {
    Name("SeraphVoice")

    Events("onPartialTranscript", "onFinalTranscript", "onPlaybackState", "onVoiceError")

    OnCreate {
      self.installAudioSessionObservers()
    }

    OnDestroy {
      self.removeAudioSessionObservers()
      self.stopListeningInternal()
      self.cleanupRecorderInternal()
      self.bargeInStopInternal()
      self.audioQueue.sync {
        self.playbackEngine?.stop()
        self.playbackEngine = nil
        self.playerNode = nil
        self.connectedFormat = nil
        self.sessionConfigured = false
      }
    }

    AsyncFunction("requestPermissions") { () async -> [String: Bool] in
      async let micGranted = self.requestMicrophonePermission()
      async let speechGranted = self.requestSpeechPermissionSyncOrAsync()
      return ["microphone": await micGranted, "speech": await speechGranted]
    }

    AsyncFunction("startListening") { (localeIdentifier: String?) throws in
      self.bargeInStopInternal()
      self.stopListeningInternal()

      try self.configureAudioSessionIfNeeded()

      let locale = localeIdentifier.flatMap { $0.isEmpty ? nil : Locale(identifier: $0) } ?? Locale(identifier: "en-US")
      guard let recognizer = SFSpeechRecognizer(locale: locale), recognizer.isAvailable else {
        throw NSError(domain: "SeraphVoice", code: 1, userInfo: [NSLocalizedDescriptionKey: "Speech recognizer unavailable"])
      }

      let request = SFSpeechAudioBufferRecognitionRequest()
      request.shouldReportPartialResults = true
      if recognizer.supportsOnDeviceRecognition {
        request.requiresOnDeviceRecognition = true
      }

      let engine = AVAudioEngine()
      let inputNode = engine.inputNode
      let recordingFormat = inputNode.outputFormat(forBus: 0)
      guard recordingFormat.sampleRate > 0, recordingFormat.channelCount > 0 else {
        throw NSError(domain: "SeraphVoice", code: 3, userInfo: [NSLocalizedDescriptionKey: "Microphone audio format unavailable"])
      }

      inputNode.installTap(onBus: 0, bufferSize: 1024, format: recordingFormat) { buffer, _ in
        request.append(buffer)
      }

      do {
        engine.prepare()
        try engine.start()
      } catch {
        inputNode.removeTap(onBus: 0)
        engine.stop()
        throw error
      }

      self.captureLock.lock()
      self.isStoppingListening = false
      let task = recognizer.recognitionTask(with: request) { [weak self] result, error in
        guard let self = self else { return }
        if let result = result {
          let text = result.bestTranscription.formattedString
          if result.isFinal {
            self.sendEvent("onFinalTranscript", ["text": text])
          } else {
            self.sendEvent("onPartialTranscript", ["text": text])
          }
        }
        if let error = error {
          self.captureLock.lock()
          let intentionalStop = self.isStoppingListening
          self.captureLock.unlock()
          if !intentionalStop {
            self.sendEvent("onVoiceError", ["message": error.localizedDescription])
          }
        }
      }
      self.speechRecognizer = recognizer
      self.recognitionRequest = request
      self.recognitionTask = task
      self.captureEngine = engine
      self.captureLock.unlock()
    }

    Function("stopListening") {
      self.stopListeningInternal()
    }

    AsyncFunction("startRecording") { () throws -> Bool in
      self.bargeInStopInternal()
      self.stopListeningInternal()
      self.cleanupRecorderInternal()

      try self.configureAudioSessionIfNeeded()

      let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("seraph-voice-\(UUID().uuidString.lowercased()).wav")
      let settings: [String: Any] = [
        AVFormatIDKey: Int(kAudioFormatLinearPCM),
        AVSampleRateKey: 16000.0,
        AVNumberOfChannelsKey: 1,
        AVLinearPCMBitDepthKey: 16,
        AVLinearPCMIsFloatKey: false,
        AVLinearPCMIsBigEndianKey: false,
      ]
      let recorder = try AVAudioRecorder(url: url, settings: settings)
      guard recorder.record() else {
        try? FileManager.default.removeItem(at: url)
        throw NSError(domain: "SeraphVoice", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to start audio recording"])
      }

      self.captureLock.lock()
      self.audioRecorder = recorder
      self.recordingFileURL = url
      self.captureLock.unlock()
      return true
    }

    AsyncFunction("stopRecording") { () throws -> String? in
      self.captureLock.lock()
      let recorder = self.audioRecorder
      let url = self.recordingFileURL
      self.audioRecorder = nil
      self.recordingFileURL = nil
      self.captureLock.unlock()

      recorder?.stop()
      guard let fileURL = url else { return nil }
      defer { try? FileManager.default.removeItem(at: fileURL) }
      let data = try Data(contentsOf: fileURL)
      return data.isEmpty ? nil : data.base64EncodedString()
    }

    AsyncFunction("enqueueAudioChunk") { (base64Wav: String, promise: Promise) in
      guard let wavData = Data(base64Encoded: base64Wav), !wavData.isEmpty else {
        promise.resolve(nil)
        return
      }
      self.audioQueue.async {
        do {
          try self.enqueueAudioChunkOnAudioQueue(wavData: wavData)
          promise.resolve(nil)
        } catch {
          promise.reject(error)
        }
      }
    }

    Function("bargeInStop") {
      self.bargeInStopInternal()
    }
  }

  private func configureAudioSessionIfNeeded() throws {
    try audioQueue.sync {
      try self.configureAudioSessionOnAudioQueue()
    }
  }

  private func configureAudioSessionOnAudioQueue() throws {
    if sessionConfigured { return }
    let session = AVAudioSession.sharedInstance()
    try session.setCategory(
      .playAndRecord,
      mode: .voiceChat,
      options: [.defaultToSpeaker, .allowBluetooth]
    )
    try session.setActive(true, options: .notifyOthersOnDeactivation)
    sessionConfigured = true
  }

  private func enqueueAudioChunkOnAudioQueue(wavData: Data) throws {
    try configureAudioSessionOnAudioQueue()

    let tempURL = FileManager.default.temporaryDirectory
      .appendingPathComponent("seraph-tts-\(UUID().uuidString.lowercased()).wav")
    try wavData.write(to: tempURL, options: .atomic)
    defer { try? FileManager.default.removeItem(at: tempURL) }

    let audioFile = try AVAudioFile(forReading: tempURL)
    let frameCount = AVAudioFrameCount(audioFile.length)
    guard frameCount > 0,
          let buffer = AVAudioPCMBuffer(pcmFormat: audioFile.processingFormat, frameCapacity: frameCount) else {
      return
    }
    try audioFile.read(into: buffer)

    let engine = self.playbackEngine ?? AVAudioEngine()
    let player = self.playerNode ?? AVAudioPlayerNode()
    if self.playbackEngine == nil {
      engine.attach(player)
      self.playbackEngine = engine
      self.playerNode = player
    }
    if self.connectedFormat != buffer.format {
      engine.disconnectNodeOutput(player)
      engine.connect(player, to: engine.mainMixerNode, format: buffer.format)
      self.connectedFormat = buffer.format
    }
    if !engine.isRunning {
      engine.prepare()
      try engine.start()
    }

    let activeGen = self.playbackGeneration
    let wasIdle = self.scheduledChunkCount == 0
    self.scheduledChunkCount += 1

    if wasIdle {
      self.sendEvent("onPlaybackState", ["playing": true])
    }

    player.scheduleBuffer(buffer) { [weak self] in
      guard let self = self else { return }
      self.audioQueue.async {
        guard self.playbackGeneration == activeGen else { return }
        self.scheduledChunkCount = max(0, self.scheduledChunkCount - 1)
        if self.scheduledChunkCount == 0 {
          self.sendEvent("onPlaybackState", ["playing": false])
        }
      }
    }
    if !player.isPlaying {
      player.play()
    }
  }

  private func stopListeningInternal() {
    captureLock.lock()
    isStoppingListening = true
    let engine = captureEngine
    let request = recognitionRequest
    let task = recognitionTask
    captureEngine = nil
    recognitionRequest = nil
    recognitionTask = nil
    speechRecognizer = nil
    captureLock.unlock()

    request?.endAudio()
    task?.cancel()
    if let engine = engine {
      engine.inputNode.removeTap(onBus: 0)
      engine.stop()
    }
  }

  private func cleanupRecorderInternal() {
    captureLock.lock()
    let recorder = audioRecorder
    let url = recordingFileURL
    audioRecorder = nil
    recordingFileURL = nil
    captureLock.unlock()

    recorder?.stop()
    if let url = url {
      try? FileManager.default.removeItem(at: url)
    }
  }

  private func bargeInStopInternal() {
    audioQueue.async {
      self.playbackGeneration &+= 1
      self.scheduledChunkCount = 0
      self.playerNode?.stop()
      self.playerNode?.reset()
      self.sendEvent("onPlaybackState", ["playing": false])
    }
  }

  private func installAudioSessionObservers() {
    let nc = NotificationCenter.default
    interruptionObserver = nc.addObserver(
      forName: AVAudioSession.interruptionNotification,
      object: AVAudioSession.sharedInstance(),
      queue: nil
    ) { [weak self] notification in
      guard let self = self,
            let info = notification.userInfo,
            let typeRaw = info[AVAudioSessionInterruptionTypeKey] as? UInt,
            let type = AVAudioSession.InterruptionType(rawValue: typeRaw) else { return }
      if type == .began {
        self.stopListeningInternal()
        self.bargeInStopInternal()
      } else {
        self.audioQueue.async { self.sessionConfigured = false }
      }
    }
    routeChangeObserver = nc.addObserver(
      forName: AVAudioSession.routeChangeNotification,
      object: AVAudioSession.sharedInstance(),
      queue: nil
    ) { [weak self] _ in
      guard let self = self else { return }
      self.audioQueue.async {
        self.playbackEngine?.stop()
        self.connectedFormat = nil
        self.sessionConfigured = false
      }
    }
  }

  private func removeAudioSessionObservers() {
    let nc = NotificationCenter.default
    if let obs = interruptionObserver {
      nc.removeObserver(obs)
      interruptionObserver = nil
    }
    if let obs = routeChangeObserver {
      nc.removeObserver(obs)
      routeChangeObserver = nil
    }
  }

  private func requestMicrophonePermission() async -> Bool {
    if #available(iOS 17.0, *) {
      return await withCheckedContinuation { continuation in
        AVAudioApplication.requestRecordPermission { granted in
          continuation.resume(returning: granted)
        }
      }
    }
    return await withCheckedContinuation { continuation in
      AVAudioSession.sharedInstance().requestRecordPermission { granted in
        continuation.resume(returning: granted)
      }
    }
  }

  private func requestSpeechPermissionSyncOrAsync() async -> Bool {
    await withCheckedContinuation { continuation in
      SFSpeechRecognizer.requestAuthorization { status in
        continuation.resume(returning: status == .authorized)
      }
    }
  }
}
