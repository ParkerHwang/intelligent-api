// Command intelligent-api runs the local-first demo server.
//
// It only listens on loopback (127.0.0.0/8, ::1, localhost): the data API
// has no app-user auth yet, so nothing beyond this computer may reach it.
// It also refuses a database role with superuser rights.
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
	listen := flag.String("listen", "127.0.0.1:8787", "address to listen on (loopback only)")
	dbURL := flag.String("db", os.Getenv("IAPI_DATABASE_URL"), "PostgreSQL URL (or IAPI_DATABASE_URL)")
	plannerName := flag.String("planner", "mock", "mock | codex (codex = your own signed-in `codex app-server`)")
	codexBin := flag.String("codex-bin", "codex", "path to the codex CLI used for `app-server` (with -planner codex)")
	tokenFile := flag.String("token-file", defaultTokenFile(), "where the local admin token is kept (0600)")
	plannerTimeout := flag.Duration("planner-timeout", planner.DefaultTimeout, "time limit for one -planner codex call (both app-server processes and the model turn); 30s to 10m")
	flag.Parse()
	if *plannerTimeout < 30*time.Second || *plannerTimeout > 10*time.Minute {
		log.Fatal("-planner-timeout must be between 30s and 10m")
	}

	if err := checkPrivate(*listen); err != nil {
		log.Fatal(err)
	}
	if *dbURL == "" {
		log.Fatal("set -db or IAPI_DATABASE_URL")
	}
	var p planner.Planner
	switch *plannerName {
	case "mock":
		p = planner.MockPlanner{}
	case "codex":
		ap := &planner.AppServerPlanner{Command: []string{*codexBin, "app-server"}, Timeout: *plannerTimeout}
		// Only asks whether a ChatGPT account is signed in; never reads auth files.
		if err := ap.CheckSignIn(context.Background()); err != nil {
			log.Printf("warning: %v (requests will fail until you sign in)", err)
		} else {
			log.Printf("codex app-server reports a ChatGPT sign-in")
		}
		p = ap
	default:
		log.Fatalf("unknown -planner %q", *plannerName)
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
	if err := checkLeastPrivilege(ctx, pool); err != nil {
		log.Fatal(err)
	}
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

var loopback = []netip.Prefix{netip.MustParsePrefix("127.0.0.0/8"), netip.MustParsePrefix("::1/128")}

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
	for _, p := range loopback {
		if p.Contains(ip) {
			return nil
		}
	}
	return fmt.Errorf("refusing to listen on %s: the data API has no app-user auth yet, so this demo serves loopback only", host)
}

// checkLeastPrivilege refuses roles that can do more than own their database.
func checkLeastPrivilege(ctx context.Context, pool *pgxpool.Pool) error {
	var user string
	var super, createRole, createDB, bypass bool
	err := pool.QueryRow(ctx, `SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls
		FROM pg_roles WHERE rolname = current_user`).Scan(&user, &super, &createRole, &createDB, &bypass)
	if err != nil {
		return err
	}
	if super || createRole || createDB || bypass {
		return fmt.Errorf("database role %q has superuser/createrole/createdb/bypassrls; connect as a plain role that only owns the demo database (see scripts/local-postgres.sh)", user)
	}
	return nil
}
