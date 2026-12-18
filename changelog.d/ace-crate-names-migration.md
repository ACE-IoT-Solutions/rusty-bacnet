---
section: Migration notes
---
- **Cargo dependencies:** Select the ACE packages together. For example, set
  `bacnet-types = { package = "ace-bacnet-types", version = "0.19.3" }`
  in Cargo.toml to keep `use bacnet_types::...` unchanged. Use the new
  package names for Cargo selectors such as `-p ace-bacnet-types`.
