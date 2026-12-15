package main

import "testing"

func TestCheckPrivate(t *testing.T) {
	for _, ok := range []string{"127.0.0.1:8787", "localhost:1", "[::1]:1", "127.0.0.2:80"} {
		if err := checkPrivate(ok); err != nil {
			t.Errorf("%s rejected: %v", ok, err)
		}
	}
	for _, bad := range []string{"0.0.0.0:8787", ":8787", "192.168.0.10:80", "100.101.102.103:80", "10.1.2.3:80", "8.8.8.8:80", "[::]:80", "example.com:80"} {
		if err := checkPrivate(bad); err == nil {
			t.Errorf("%s accepted", bad)
		}
	}
}
