// Command intelligent-api runs the local-first demo server.
//
// It only listens on loopback or private addresses (127.0.0.0/8, ::1,
// 10/8, 172.16/12, 192.168/16, 100.64/10 for tailnets). There is no public
// mode in this demo.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/ParkerHwang/intelligent-api/internal/api"
	"github.com/ParkerHwang/intelligent-api/internal/engine"
	"github.com/ParkerHwang/intelligent-api/internal/planner"
)

func main() {
	listen := flag.String("listen", "127.0.0.1:8787", "address to listen on (loopback or private only)")
	dbURL := flag.String("db", os.Getenv("IAPI_DATABASE_URL"), "PostgreSQL URL (or IAPI_DATABASE_URL)")
	plannerName := flag.String("planner", "mock", "mock | codex (codex is not wired in this demo)")
	tokenFile := flag.String("token-file", defaultTokenFile(), "where the local admin token is kept (0600)")
	flag.Parse()

	if err := checkPrivate(*listen); err != nil {
		log.Fatal(err)
	}
	if *dbURL == "" {
		log.Fatal("set -db or IAPI_DATABASE_URL")
	}
	var p planner.Planner = planner.MockPlanner{}
	if *plannerName == "codex" {
		p = planner.CodexPlanner{}
	}
	token, err := adminToken(*tokenFile)
	if err != nil {
		log.Fatal(err)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()
	pool, err := pgxpool.New(ctx, *dbURL)
	if err != nil {
		log.Fatal(err)
	}
	defer pool.Close()
	eng := engine.New(pool, p)
	if err := eng.Migrate(ctx); err != nil {
		log.Fatalf("migrate: %v", err)
	}
	srv := &http.Server{Addr: *listen, Handler: (&api.Server{Engine: eng, AdminToken: token}).Handler(),
		ReadHeaderTimeout: 5 * time.Second}
	go func() { <-ctx.Done(); _ = srv.Shutdown(context.Background()) }()
	log.Printf("intelligent-api listening on http://%s (planner: %s, admin token in %s)", *listen, p.Name(), *tokenFile)
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}

func defaultTokenFile() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".intelligent-api", "admin-token")
}

// adminToken reads IAPI_ADMIN_TOKEN, else the token file, else makes one.
func adminToken(path string) (string, error) {
	if t := os.Getenv("IAPI_ADMIN_TOKEN"); t != "" {
		return t, nil
	}
	if b, err := os.ReadFile(path); err == nil {
		return strings.TrimSpace(string(b)), nil
	}
	buf := make([]byte, 24)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	t := hex.EncodeToString(buf)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return "", err
	}
	return t, os.WriteFile(path, []byte(t+"\n"), 0o600)
}

var privateNets = []netip.Prefix{
	netip.MustParsePrefix("127.0.0.0/8"), netip.MustParsePrefix("::1/128"),
	netip.MustParsePrefix("10.0.0.0/8"), netip.MustParsePrefix("172.16.0.0/12"),
	netip.MustParsePrefix("192.168.0.0/16"), netip.MustParsePrefix("100.64.0.0/10"),
	netip.MustParsePrefix("fc00::/7"),
}

func checkPrivate(addr string) error {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return err
	}
	if host == "localhost" {
		return nil
	}
	ip, err := netip.ParseAddr(host)
	if err != nil {
		return fmt.Errorf("listen host must be an IP address or localhost, got %q", host)
	}
	for _, p := range privateNets {
		if p.Contains(ip) {
			return nil
		}
	}
	return fmt.Errorf("refusing to listen on %s: this demo only serves loopback or private networks", host)
}
