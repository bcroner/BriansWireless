import unittest

from brianswireless import crypto as x
from .helpers import CarrierCase, Usim

h = bytes.fromhex
K, RAND = h("465b5ce8b199b49faa5f0a2ee238a6bc"), h("23553cbe9637a89d218ae64dae47bf35")
OPC = h("cd63cb71954a9f4e48a5994e37a02baf")
CK, IK = h("b40ba9a3c58b2a05bbf0d987b21bf8cb"), h("f769bcd751044604127672711c6d3441")
RES, HIDDEN = h("a54211d5e3ba50bf"), h("55f328b43577")


class Vectors(unittest.TestCase):
    def test_aes_fips197(self):
        self.assertEqual(x.aes128(h("000102030405060708090a0b0c0d0e0f"), h("00112233445566778899aabbccddeeff")).hex(),
                         "69c4e0d86a7b0430d8cdb78070b4c55a")
        self.assertEqual(x.aes128(h("2b7e151628aed2a6abf7158809cf4f3c"), h("3243f6a8885a308d313198a2e0370734")).hex(),
                         "3925841d02dc09fbdc118597196a0b32")

    def test_milenage_3gpp_set_1(self):
        self.assertEqual(x.make_opc(K, h("cdc202d5123e20f62b6d676ac72cb318")), OPC)
        self.assertEqual(x.f1(K, OPC, RAND, h("ff9bb4d0b607"), h("b9b9")), (h("4a9ffac354dfafb3"), h("01cfaf9ec4e871e9")))
        self.assertEqual(x.f2345(K, OPC, RAND), (RES, CK, IK, h("aa689c648370"), h("451e8beca43b")))

    def test_kasme_matches_open5gs(self):
        hidden = x.xor(h("fd8eef40df7d"), h("aa689c648370"))
        self.assertEqual(x.kasme(CK, IK, h("024830"), hidden).hex(),
                         "238e457e0f758badbca8d34bb2612c10428d426757cb5553b2b184fa64bfc549")

    def test_5g_keys_match_open5gs(self):
        # Expected values were produced by Open5GS's own C functions.
        name = x.serving_network("999", "70")
        self.assertEqual(name, "5G:mnc070.mcc999.3gppnetwork.org")
        self.assertEqual(x.kausf(CK, IK, name, HIDDEN).hex(),
                         "75e57ab670ad4d0c1ee03b6e68250af7bd0e66ab2f9d74f5faccd126dc25d69c")
        self.assertEqual(x.res_star(CK, IK, name, RAND, RES).hex(), "dd7ccf2eb8c36ef1f67062c553788357")

    def test_plmn(self):
        self.assertEqual(x.plmn_bytes("001", "01").hex(), "00f110")
        self.assertEqual(x.plmn_bytes("310", "260").hex(), "130062")

    def test_vault(self):
        v = x.Vault(b"m" * 32)
        blob = v.seal(K, "a")
        self.assertNotIn(K, blob)
        self.assertEqual(v.open(blob, "a"), K)
        for bad in (lambda: v.open(blob, "b"), lambda: v.open(blob[:-1] + bytes([blob[-1] ^ 1]), "a"),
                    lambda: x.Vault(b"n" * 32).open(blob, "a")):
            self.assertRaises(ValueError, bad)


class Network(CarrierCase):
    def test_phone_and_network_agree(self):
        self.line()
        sim = Usim(self.cards[0])
        for _ in range(3):
            v = self.c.auth_vector(self.imsi)
            word, (res, ck, ik, hidden) = sim.challenge(h(v["rand"]), h(v["autn"]))
            self.assertEqual((word, res.hex()), ("ok", v["4g"]["xres"]))
            name = x.serving_network("001", "01")
            self.assertEqual(x.res_star(ck, ik, name, h(v["rand"]), res).hex(), v["5g"]["xres_star"])
            self.assertEqual(x.kausf(ck, ik, name, hidden).hex(), v["5g"]["kausf"])

    def test_replay_resync_and_forgery(self):
        self.line()
        sim = Usim(self.cards[0], sqn=1_000_000)
        v = self.c.auth_vector(self.imsi)
        word, auts = sim.challenge(h(v["rand"]), h(v["autn"]))
        self.assertEqual(word, "resync")
        self.fails("bad_resync", self.c.auth_vector, self.imsi, resync=(h(v["rand"]), auts[:-1] + b"\0"))
        v = self.c.auth_vector(self.imsi, resync=(h(v["rand"]), auts))
        self.assertEqual(sim.challenge(h(v["rand"]), h(v["autn"]))[0], "ok")
        self.assertEqual(sim.challenge(h(v["rand"]), h(v["autn"]))[0], "resync")   # replay refused
        self.assertEqual(Usim(self.cards[1]).challenge(h(v["rand"]), h(v["autn"]))[0], "reject")

    def test_no_service_no_vector(self):
        self.fails("no_line", self.c.auth_vector, self.cards[3]["imsi"])
        self.c.block(self.line(), "stolen")
        self.fails("not_active", self.c.auth_vector, self.imsi)
