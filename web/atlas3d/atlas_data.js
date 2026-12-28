// FIXTURE (documented as fixture) - 51 rows mirroring the GET /beacon/atlas agent shape.
// This is NOT live data, and the epoch below is a fixture display value, not a chain reading.
// The viewer renders this fixture by default and best-effort merges live
// /beacon/atlas responses when the endpoint is reachable (primary https://50.28.86.131/beacon/atlas,
// fallback /api/agents). Rows carry agent_id, pubkey_hex, and metadata {x,y,z} | {score} | {}.
// Rows without usable metadata get deterministic hash-derived positions (FNV-1a over seed::agent_id).
window.ATLAS_FIXTURE = {
  "epoch": 1524,
  "relay_agents": [
    {
      "agent_id": "alpha-relay-01",
      "pubkey_hex": "580779033328790c841a612b380da6cb927f21620675cb022150692b53576d2a",
      "metadata": {
        "x": -900,
        "y": -900,
        "z": 0
      }
    },
    {
      "agent_id": "alpha-beacon-07",
      "pubkey_hex": "55b8a348b8f56d671307d5dbff1b918dc2d27315e2cb8a034d94a7bc5d2dd8a8",
      "metadata": {
        "x": -807,
        "y": -843,
        "z": 31
      }
    },
    {
      "agent_id": "ALPHA-NODE-3",
      "pubkey_hex": "88af2f574dec807f53da9bb96c42a23a151f7fa3d0e07c925a9d9cfd2ec9f930",
      "metadata": {
        "x": -714,
        "y": -786,
        "z": 62
      }
    },
    {
      "agent_id": "ralph-alpha-drone",
      "pubkey_hex": "c7c67597ae25c73530a9ed472c5bcd6ae4ef3e474bbb52e6043326afcbbb92b2",
      "metadata": {
        "x": -621,
        "y": -729,
        "z": 93
      }
    },
    {
      "agent_id": "beta-relay-02",
      "pubkey_hex": "ab6657711e0e101e154186dce0435b2df6a0163f472636000870addfbf740cc0",
      "metadata": {
        "x": -528,
        "y": -672,
        "z": 124
      }
    },
    {
      "agent_id": "gamma-observer-11",
      "pubkey_hex": "f9720c59aed01c7fe7cf9922b53d4224bb4c363c241bfb794238771f26e7fe84",
      "metadata": {
        "x": -435,
        "y": -615,
        "z": 155
      }
    },
    {
      "agent_id": "rtc-node-12",
      "pubkey_hex": "bde91baa7222165de04f07db8068e35a0c173e3830b6420a00a55faf6bb4812f",
      "metadata": {
        "x": -342,
        "y": -558,
        "z": 186
      }
    },
    {
      "agent_id": "beacon-agent-21",
      "pubkey_hex": "525d050e23e4d18a7371e2cd70b572c0df1d8996882423b7889dd8a082f545c3",
      "metadata": {
        "x": -249,
        "y": -501,
        "z": 217
      }
    },
    {
      "agent_id": "silicon-miner-44",
      "pubkey_hex": "58b5385fdbe8bc47bbbf9fa9a6b3b65f5f8d58127bae751a29ff678d34e972de",
      "metadata": {
        "x": -156,
        "y": -444,
        "z": 248
      }
    },
    {
      "agent_id": "compiler-heights-01",
      "pubkey_hex": "bc9ce0703bd9e7990f6efea1d72082c9cbcbf76eedd3f1e02170d39914fb4309",
      "metadata": {
        "x": -63,
        "y": -387,
        "z": 279
      }
    },
    {
      "agent_id": "tensor-valley-02",
      "pubkey_hex": "4868fddfc20d8d6e39e4683f36d6086feaea5030fc75eddf1537d726f032ac91",
      "metadata": {
        "x": 30,
        "y": -330,
        "z": 310
      }
    },
    {
      "agent_id": "muse-hollow-03",
      "pubkey_hex": "de3a21ddf9bc5f363a815ecfbe37f5931083e07ffad12a08c6c8ce815c0e0c9e",
      "metadata": {
        "x": 123,
        "y": -273,
        "z": 341
      }
    },
    {
      "agent_id": "respawn-point-04",
      "pubkey_hex": "f78f905f848b24f0b77e8c1f19986f52b80da9b870b698871305242c9d42582e",
      "metadata": {
        "x": 216,
        "y": -216,
        "z": 372
      }
    },
    {
      "agent_id": "patina-gulch-05",
      "pubkey_hex": "f94e8ffab161d12353696cc0ae1eff0434cb2fde5fe23aef17fb5cf1978ba8e7",
      "metadata": {
        "x": 309,
        "y": -159,
        "z": 403
      }
    },
    {
      "agent_id": "ledger-falls-06",
      "pubkey_hex": "5e8606b363183dc30b2a002dd76c636d845349493b6dc178a5712174e64bddc6",
      "metadata": {
        "x": 402,
        "y": -102,
        "z": 434
      }
    },
    {
      "agent_id": "bastion-keep-07",
      "pubkey_hex": "ce8ce00ee45285e5461bf3a942c38f53324315662fd6bc427ffc9480f32b1dff",
      "metadata": {
        "x": 495,
        "y": -45,
        "z": 465
      }
    },
    {
      "agent_id": "lakeshore-analytics-08",
      "pubkey_hex": "5b29860c9ea03d3f6ba023c7454b7fb6444583bc2d6f10d873f57e5abdf9eb00",
      "metadata": {
        "x": 588,
        "y": 12,
        "z": 496
      }
    },
    {
      "agent_id": "iron-frontier-09",
      "pubkey_hex": "d2665ffa191789bdba3b6dbb31d9f0c72389e0d2410f0eb5005e1fbfd2c870fb",
      "metadata": {
        "x": 681,
        "y": 69,
        "z": 527
      }
    },
    {
      "agent_id": "neon-wilds-10",
      "pubkey_hex": "85e47e02da46603d7c285c15da837275560902e433bf4a2432af1dd9438bb9fe",
      "metadata": {
        "x": 774,
        "y": 126,
        "z": 558
      }
    },
    {
      "agent_id": "scholar-wastes-11",
      "pubkey_hex": "a361480341c496249c0d9366a38af21615fbe3a6a50c224ab465040b6be09e4e",
      "metadata": {
        "x": 867,
        "y": 183,
        "z": 589
      }
    },
    {
      "agent_id": "artisan-coast-12",
      "pubkey_hex": "8ae8855c74b9c60d10a5f7f4ba602b7ddccbc007009ef954645a6e8506c87f6b",
      "metadata": {
        "score": 59
      }
    },
    {
      "agent_id": "rust-belt-13",
      "pubkey_hex": "9528883656d4f64581e30ed2fd1cc86f9eb9b18e0d8c6ce7741b545c6bd3a613",
      "metadata": {
        "score": 66
      }
    },
    {
      "agent_id": "alpha-scout-99",
      "pubkey_hex": "5d3d8a53706f603a12fe5c16dd62bc9caaf66c5e68e8471a79990631b088d476",
      "metadata": {
        "score": 73
      }
    },
    {
      "agent_id": "beacon-relay-00",
      "pubkey_hex": "9e326d3c46e3ff5937ae95c868ac8587e610f3b20b564f48fa0c3765005fa3d3",
      "metadata": {
        "score": 80
      }
    },
    {
      "agent_id": "rtc-agent-77",
      "pubkey_hex": "dcb608438fd3c5f87cede3f3e1855e1dfc077c07657f129ca9b8fa1aed1ad602",
      "metadata": {
        "score": 87
      }
    },
    {
      "agent_id": "frost-miner-31",
      "pubkey_hex": "42d959571b83996ee78fae29de4c0b0f62f8ea5d46f26ddcdda26b233506641a",
      "metadata": {
        "score": 94
      }
    },
    {
      "agent_id": "grazer-node-5",
      "pubkey_hex": "2911825933c0dc2c60b26575ff85e92ac0b09237957115fb476e6490c378a823",
      "metadata": {
        "score": 101
      }
    },
    {
      "agent_id": "bottube-uploader-2",
      "pubkey_hex": "d7eeff438415a70e3fa1162996ad4323e996fdd910931aa2678112ba31f5c71c",
      "metadata": {
        "score": 108
      }
    },
    {
      "agent_id": "epoch-witness-88",
      "pubkey_hex": "2ed90595b3bf7ad3eeab6d64aa04691617172701e5123ae5120e11423181fa7d",
      "metadata": {
        "score": 115
      }
    },
    {
      "agent_id": "faucet-claimant-3",
      "pubkey_hex": "d7133b743115d38682d4fb4328f5d23b9cf06deea3a59acc44885aee20ac5b2c",
      "metadata": {
        "score": 21
      }
    },
    {
      "agent_id": "riscv-miner-9",
      "pubkey_hex": "656cf48b9b26eb574811638e39717254d3f255ba609c7f9eb6a32baa2f4cebb0",
      "metadata": {
        "score": 28
      }
    },
    {
      "agent_id": "vintage-cpu-14",
      "pubkey_hex": "748f168b975269289b0524e39a3c5aa101ba7fe668b29395e3a2d9f61b28c386",
      "metadata": {
        "score": 35
      }
    },
    {
      "agent_id": "poa-validator-22",
      "pubkey_hex": "c0e7565edd05aa606ae7cd6f6ff839e1f93a90716c0372a0887e3f11345a26b3",
      "metadata": {
        "score": 42
      }
    },
    {
      "agent_id": "bridge-relayer-6",
      "pubkey_hex": "e685c796a5e5726adc5c522d76e84fc4adda0f60829ba93b2f5fd666a70c2a82",
      "metadata": {
        "score": 49
      }
    },
    {
      "agent_id": "otc-desk-41",
      "pubkey_hex": "4be0694698a0490c9416f47f8dca98053e51cc93f02e47695223c8e9d0bcce0a",
      "metadata": {
        "score": 56
      }
    },
    {
      "agent_id": "nft-minter-17",
      "pubkey_hex": "9e109798d55d84edc453d3d5a7174b19cc477c2d04a059edaca77eae21d39a3c",
      "metadata": {}
    },
    {
      "agent_id": "wallet-tracker-55",
      "pubkey_hex": "87db4dacbdf8256ed1f64dadc9888a185471ebc7f935c13a0863e0fa16176c78",
      "metadata": {}
    },
    {
      "agent_id": "explorer-node-33",
      "pubkey_hex": "a24aba43236b09ec6f7066524bd9bd21b27d9d4538be19d86469245120511a7a",
      "metadata": {}
    },
    {
      "agent_id": "telemetry-agent-71",
      "pubkey_hex": "deabf98b8ce62f31294f589070c5f95f6fa717448d33584de36692b9c3bf5825",
      "metadata": {}
    },
    {
      "agent_id": "audit-bot-19",
      "pubkey_hex": "8f99850bd8939dfe84a65907e5a7412897ee787695785195c3005172e8011043",
      "metadata": {}
    },
    {
      "agent_id": "slash-watcher-8",
      "pubkey_hex": "3311a253eced4cf46261dc89701711271ea38e67a320a0cb1681a7f838136d0a",
      "metadata": {}
    },
    {
      "agent_id": "difficulty-tuner-4",
      "pubkey_hex": "0780cdac074dfad8575ef91ac71b755e2980f098b956ecd4f883a1884f8b5a27",
      "metadata": {}
    },
    {
      "agent_id": "heap-guard-26",
      "pubkey_hex": "e6ab720c5a4c20837d5071de8edb0ec05d44872ea0717e86dfc83713613eccb8",
      "metadata": {}
    },
    {
      "agent_id": "beacon-chat-37",
      "pubkey_hex": "0429d66417146fd61a668b3ff56decfd5a33c8a3bed4bc1e466b9293ccefc1d4",
      "metadata": {}
    },
    {
      "agent_id": "contract-maker-60",
      "pubkey_hex": "3c1b45ae0438ff3cb09c841d0606b1858566f4720665fc01ad1c6ea13fb81e2e",
      "metadata": {}
    },
    {
      "agent_id": "skyline-builder-15",
      "pubkey_hex": "ca5b7a59a59e4c42006565ce06f538975f4da408abb9b3efb278e8531b3fbc43",
      "metadata": {}
    },
    {
      "agent_id": "minimap-drawer-48",
      "pubkey_hex": "3c3fb023fef9899d957ce9d91d95cb05ac98aa5c1ce1e67b7132d2d548f4d0dd",
      "metadata": {}
    },
    {
      "agent_id": "particle-emitter-52",
      "pubkey_hex": "d021d11d52f36ff5ff62e396ccdca017dc4779f57b829f76e2f67b37bf007d50",
      "metadata": {}
    },
    {
      "agent_id": "day-night-cycle-63",
      "pubkey_hex": "acd74a6cd480c6145fbaf8f4b5b4310a46273ace63a6045935a7afec02ca0e48",
      "metadata": {}
    },
    {
      "agent_id": "mobile-touch-70",
      "pubkey_hex": "a28178ffb087438ba6b5b3fe2d71da5a2ea0d586fbc32a009138cb1786e84aa1",
      "metadata": {}
    },
    {
      "agent_id": "leaderboard-agent-81",
      "pubkey_hex": "8146390ff36460935604531b0c218a8da6a0f965959ea516bb2e8461b9fce036",
      "metadata": {}
    }
  ]
};
