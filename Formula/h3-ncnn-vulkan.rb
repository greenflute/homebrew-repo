class H3NcnnVulkan < Formula
  desc "ncnn Vulkan implementation of MiniMax-H3 video and audio generation"
  homepage "https://github.com/nihui/h3-ncnn-vulkan"
  version "20261210"
  url "https://github.com/nihui/h3-ncnn-vulkan/releases/download/#{version}/h3-ncnn-vulkan-#{version}-macos.zip"
  sha256 "835d3038802797e759828048aa78ece864c529ecf4a513c83dc1995965da2487"
  license "Apache-2.0"

  livecheck do
    url "https://github.com/nihui/h3-ncnn-vulkan"
    strategy :github_latest
  end

  depends_on :macos

  def install
    # Homebrew stages this archive in its single top-level directory, so
    # buildpath already points at h3-ncnn-vulkan-#{version}-macos.
    libexec.install buildpath.children
    bin.install_symlink libexec/"h3-ncnn-vulkan"
  end

  def caveats
    <<~EOS
      The executable is installed, but model weights are not included. The basic
      text-to-video-and-audio model set is about 128 GB; the complete model folder
      is about 206 GB. Follow the upstream README to download the model files.

      By default, the program looks for models/h3 in the current directory. Use
      -m /path/to/models/h3 to select another model directory.

      Upstream usage and model instructions:
        https://github.com/nihui/h3-ncnn-vulkan#download
    EOS
  end

  test do
    assert_match "Usage: h3-ncnn-vulkan [options]", shell_output("#{bin}/h3-ncnn-vulkan -h")
  end
end
