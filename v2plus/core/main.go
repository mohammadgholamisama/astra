package main

import (
	"bufio"
	"github.com/xtls/xray-core/core"
	_ "github.com/xtls/xray-core/main/distro/all"
	"os"
)

func main() {
	input := bufio.NewReader(os.Stdin)
	config, err := input.ReadBytes('\n')
	if err != nil {
		os.Exit(1)
	}
	server, err := core.StartInstance("json", config)
	if err != nil {
		os.Exit(2)
	}
	defer server.Close()
	os.Stdout.WriteString("ready\n")
	input.ReadByte()
}
