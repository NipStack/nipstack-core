# 90C `check.platform.system` synthetic qualification

The owner reviewed these exact synthetic reconstructions and their independently
authored [parser/Schema oracles](expected.json) in
[#62](https://github.com/NipStack/nipstack-core/issues/62). All version values,
paths and annotations are test values, not claims about published releases or
image availability. These are not excerpts from device captures.

| Case | Public syntax reference | Represented variation |
| --- | --- | --- |
| [S01](s01-n5k.txt) | [Cisco N5K/N5500 upgrade guide](https://www.cisco.com/c/en/us/td/docs/switches/datacenter/nexus5500/sw/upgrade/738_N1_1/n5500_upgrade_downgrade_738_n1_1.html) | Separate kickstart and system labels, appended train and `bootflash:///`. Only the system version is observed. |
| [S02](s02-n7k.txt) | [Cisco N7K hardware guide](https://www.cisco.com/c/en/us/td/docs/switches/datacenter/hw/nexus7000/installation/guide/n7k_hig_book/n7k_managing_sys_hw.html), [NX-OS 8.4 release notes](https://www.cisco.com/c/en/us/td/docs/switches/datacenter/nexus7000/sw/release/notes/cisco_nexus7000_release_notes_84.html) | Banner, `system` label, simple release shape and `bootflash:/`; spacing is varied deliberately. |
| [S03](s03-n9k.txt) | [Cisco N9K conversion guide](https://www.cisco.com/c/en/us/td/docs/switches/datacenter/aci/apic/sw/kb/b_KB_Converting_N9KSwitch_NXOSStandaloneMode_to_ACIMode.html), [NX-OS 10.3(4a)M release notes](https://www.cisco.com/c/en/us/td/docs/dcn/nx-os/nexus9000/103x/release-notes/cisco-nexus-9000-nxos-release-notes-1034a.html), [public N9Kv example](https://www.pinglabz.com/nx-os-fundamentals/) | `NXOS` label, patch letter and separate bracketed annotation. The annotation is invented. |
| [S04](s04-aci.txt) | [Cisco ACI switch baseline health](https://www.cisco.com/c/en/us/support/docs/cloud-systems-management/application-policy-infrastructure-controller-apic/225960-troubleshoot-aci-switch-baseline-health.html) | ACI image path/name; the banner and annotation are assembled for this test. |

S01-S03 confirm the fingerprint and return the JSON oracles. S04 matches the
parser in isolation but must produce `FINGERPRINT_MISMATCH / FINGERPRINT`
through the Runtime; the Feature is skipped without parsing. S05-S15 are
the exact derived perturbations specified in #62, constructed in
[the tests](../../../../../unit/test_nxos_bundled_profile.py). S05-S08
also reject at fingerprint; S09-S11 and S13-S15 fail parsing; S12 fails
Schema validation because the parser returns `{}`. The historical [P0
inputs and oracles](../show_version/) are separate parser regressions.

The review covers these synthetic cases and approved test perturbations only.
Public references substantiate syntax, not permission to reproduce captures.
No new source material or real device output is authorized by this review.
These cases do not qualify real firmware, transport connectivity or universal
ACI detection.
