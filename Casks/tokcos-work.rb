cask "tokcos-work" do
  version "1.7.0"

  on_arm do
    sha256 "266b5a15e66e901fa6bf253bfc882c64a955e04885a719baea05d4786f41939e"

    url "https://tokcos-agent-1328134559.cos.eu-frankfurt.myqcloud.com/" \
        "tokcos-gui/release/#{version}/Tokcos%20Work-#{version}-arm64-mac.zip"
  end
  on_intel do
    sha256 "f11d5a8d25c5574788670f6833f12fefeb327fd16201bddbb518bf4869ea69a6"

    url "https://tokcos-agent-1328134559.cos.eu-frankfurt.myqcloud.com/" \
        "tokcos-gui/release/#{version}/Tokcos%20Work-#{version}-x64-mac.zip"
  end

  name "Tokcos Work"
  desc "Desktop app for building AI workflows and managing local MCP servers"
  homepage "https://www.tokcos.com/"

  livecheck do
    url "https://tokcos-agent-1328134559.cos.eu-frankfurt.myqcloud.com/tokcos-gui/release/latest.json"
    strategy :json do |json|
      json["version"]
    end
  end

  depends_on :macos

  app "Tokcos Work.app"

  caveats <<~EOS
    The upstream app is not signed with an Apple Developer ID and may be blocked by Gatekeeper.
  EOS
end
