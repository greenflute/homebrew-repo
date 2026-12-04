cask "locmodel" do
  version "3.7.1"
  sha256 :no_check # The official download page does not publish a checksum.

  url "https://dl.locmodel.com/LocModel_#{version}_universal.dmg"
  name "LocModel"
  desc "Local AI model deployment and studio"
  homepage "https://locmodel.com/"

  livecheck do
    # The official changelog links the current universal macOS DMG with its
    # version in the filename.
    url "https://locmodel.com/changelog.html"
    regex(%r{https://dl\.locmodel\.com/LocModel_(\d+(?:\.\d+)+)_universal\.dmg}i)
  end

  depends_on :macos

  app "LocModel.app"

  caveats <<~EOS
    LocModel is not signed or notarized. macOS may block the first launch.
    The official instructions use:
      sudo xattr -rd com.apple.quarantine /Applications/LocModel.app
  EOS
end
