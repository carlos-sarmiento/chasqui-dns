package main

import (
	"flag"
	"fmt"
	"net"
	"os"
	"sync"
	"sync/atomic"
	"time"

	"github.com/miekg/dns"
)

func main() {
	host := flag.String("host", "git.corp.example", "hostname to query")
	server := flag.String("server", "10.0.50.1", "DNS server address")
	port := flag.String("port", "53", "DNS server port")
	qtype := flag.String("type", "A", "query type (A, AAAA, CNAME, MX, TXT, NS, SOA)")
	rate := flag.Int("rate", 1000, "queries per second")
	duration := flag.Int("duration", 10, "test duration in seconds")
	workers := flag.Int("workers", 0, "number of worker goroutines (default: rate/10, min 50)")
	timeout := flag.Duration("timeout", 2*time.Second, "per-query timeout")
	protocol := flag.String("proto", "udp", "protocol: udp or tcp")
	flag.Parse()

	qtyp, ok := dns.StringToType[*qtype]
	if !ok {
		fmt.Fprintf(os.Stderr, "unknown query type: %s\n", *qtype)
		os.Exit(1)
	}

	if *workers == 0 {
		*workers = *rate / 10
		if *workers < 50 {
			*workers = 50
		}
	}

	addr := net.JoinHostPort(*server, *port)
	total := *rate * *duration

	fqdn := dns.Fqdn(*host)

	fmt.Printf("Polling %s %s @ %s (%s): ~%d req/s for %ds (%d total, %d workers)\n",
		fqdn, *qtype, addr, *protocol, *rate, *duration, total, *workers)
	fmt.Printf("Started at %s\n", time.Now().Format(time.RFC3339))

	start := time.Now()

	var success, fail atomic.Int64
	var sent atomic.Int64

	work := make(chan struct{}, *workers*2)

	var wg sync.WaitGroup

	// Progress reporter
	go func() {
		ticker := time.NewTicker(500 * time.Millisecond)
		defer ticker.Stop()
		for range ticker.C {
			elapsed := time.Since(start).Seconds()
			if elapsed <= 0 {
				continue
			}
			s, f := success.Load(), fail.Load()
			done := s + f
			queued := sent.Load()
			inflight := queued - done
			failPct := 0.0
			if done > 0 {
				failPct = float64(f) / float64(done) * 100
			}
			fmt.Fprintf(os.Stderr, "\r\033[K[%5.1fs] sent: %d/%d  done: %d  inflight: %d  ok: %d  fail: %d (%.1f%%)  rate: %.0f q/s",
				elapsed, queued, total, done, inflight, s, f, failPct, float64(done)/elapsed)
			if done >= int64(total) {
				return
			}
		}
	}()

	// Start worker pool
	for w := 0; w < *workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			c := &dns.Client{
				Net:     *protocol,
				Timeout: *timeout,
			}
			m := new(dns.Msg)
			for range work {
				m.Id = dns.Id()
				m.RecursionDesired = true
				m.Question = []dns.Question{{Name: fqdn, Qtype: qtyp, Qclass: dns.ClassINET}}
				m.Answer = nil
				m.Ns = nil
				m.Extra = nil

				r, _, err := c.Exchange(m, addr)
				if err != nil || r == nil || r.Rcode != dns.RcodeSuccess || len(r.Answer) == 0 {
					fail.Add(1)
				} else {
					success.Add(1)
				}
			}
		}()
	}

	// Pace queries using a ticker for sub-millisecond precision
	interval := time.Second / time.Duration(*rate)

	// For very high rates, batch sends per tick to avoid ticker overhead
	if interval < time.Microsecond {
		// At >1M req/s the ticker can't keep up; batch per millisecond
		batchSize := *rate / 1000
		ticker := time.NewTicker(time.Millisecond)
		batchSent := 0
		for batchSent < total {
			<-ticker.C
			n := batchSize
			if batchSent+n > total {
				n = total - batchSent
			}
			for i := 0; i < n; i++ {
				work <- struct{}{}
			}
			batchSent += n
			sent.Add(int64(n))
		}
		ticker.Stop()
	} else {
		// Standard per-query pacing
		for i := 0; i < total; i++ {
			work <- struct{}{}
			sent.Add(1)
			expected := time.Duration(i+1) * interval
			if sleep := expected - time.Since(start); sleep > 0 {
				time.Sleep(sleep)
			}
		}
	}

	close(work)
	wg.Wait()

	fmt.Fprintf(os.Stderr, "\r\033[K")

	wall := time.Since(start).Seconds()
	s := success.Load()
	f := fail.Load()
	totalDone := s + f
	failPct := 0.0
	if totalDone > 0 {
		failPct = float64(f) / float64(totalDone) * 100
	}
	actualRate := float64(totalDone) / wall

	fmt.Println()
	fmt.Println("=== Results ===")
	fmt.Printf("Total queries:  %d\n", totalDone)
	fmt.Printf("Success:        %d\n", s)
	fmt.Printf("Failed:         %d\n", f)
	fmt.Printf("Failure rate:   %.2f%%\n", failPct)
	fmt.Printf("Wall time:      %.2fs\n", wall)
	fmt.Printf("Actual rate:    %.0f req/s\n", actualRate)
}
