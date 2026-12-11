Pod::Spec.new do |s|
  s.name           = 'SeraphCredentials'
  s.version        = '1.0.0'
  s.summary        = 'Device-only Seraph Coach pairing'
  s.description    = 'Stores the Coach pairing in the local iOS Keychain.'
  s.author         = 'Seraph'
  s.license        = { :type => 'MIT' }
  s.homepage       = 'https://github.com/seraph-quest/seraph'
  s.platforms      = { :ios => '16.4' }
  s.source         = { :git => '' }
  s.static_framework = true
  s.dependency 'ExpoModulesCore'
  s.source_files = '**/*.swift'
end
