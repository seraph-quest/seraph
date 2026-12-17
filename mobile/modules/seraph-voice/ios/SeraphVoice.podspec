Pod::Spec.new do |s|
  s.name           = 'SeraphVoice'
  s.version        = '1.0.0'
  s.summary        = 'Low-latency iOS voice engine for Seraph'
  s.description    = 'AVAudioSession, SFSpeechRecognizer capture, and gapless AVAudioPlayerNode WAV playback with hardware barge-in.'
  s.author         = 'Seraph'
  s.license        = { :type => 'MIT' }
  s.homepage       = 'https://github.com/seraph-quest/seraph'
  s.platforms      = { :ios => '16.4' }
  s.source         = { :git => '' }
  s.static_framework = true
  s.dependency 'ExpoModulesCore'
  s.frameworks     = 'AVFoundation', 'Speech'
  s.source_files   = '**/*.swift'
end
