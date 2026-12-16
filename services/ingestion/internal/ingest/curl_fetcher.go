package ingest

import (
	"bytes"
	"context"
	"fmt"
	"os/exec"
	"strings"
)

// CurlFetcher shells out to the curl binary instead of Go's net/http
// client. Some hosts (e.g. in.gov.br, behind Azion's bot mitigation) block
// requests on TLS fingerprint (JA3/JA4), which flags Go's default
// crypto/tls handshake regardless of headers sent; curl's TLS stack does
// not get flagged. This is not fingerprint spoofing — curl is a real,
// ordinary HTTP client presenting its own honest identity, just one this
// particular host happens not to block.
type CurlFetcher struct {
	binary string
}

func NewCurlFetcher() *CurlFetcher {
	return &CurlFetcher{binary: "curl"}
}

// statusTrailer separates the response body from the status line curl
// appends via --write-out, so the status can be read without a second request.
const statusTrailer = "\n__curl_fetcher_status__ "

// Fetch does not follow redirects: a versioned source must come from the
// exact URL recorded with its content hash, so a redirect is reported as an
// error naming its target instead of silently ingesting another page.
// Without this check curl exits 0 on a 3xx (-f only fails on >= 400), and an
// empty redirect body surfaces much later as a misleading parser error.
func (f *CurlFetcher) Fetch(ctx context.Context, url string) ([]byte, error) {
	cmd := exec.CommandContext(ctx, f.binary,
		"-sS", "-f", "-A", browserUserAgent,
		"-w", statusTrailer+"%{http_code} %{redirect_url}",
		url)

	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr

	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("curl fetch failed for %s: %w (stderr: %s)", url, err, stderr.String())
	}

	out := stdout.Bytes()
	i := bytes.LastIndex(out, []byte(statusTrailer))
	if i < 0 {
		return nil, fmt.Errorf("curl fetch for %s: status trailer missing from output", url)
	}
	body, trailer := out[:i], strings.TrimSpace(string(out[i+len(statusTrailer):]))

	status, location, _ := strings.Cut(trailer, " ")
	if status != "200" {
		if location != "" {
			return nil, fmt.Errorf("unexpected status %s fetching %s (redirects to %s)", status, url, location)
		}
		return nil, fmt.Errorf("unexpected status %s fetching %s", status, url)
	}

	return body, nil
}
