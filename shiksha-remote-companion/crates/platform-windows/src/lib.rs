//! Windows implementations of the core's traits.
//!
//! Today: a DPAPI-backed [`dpapi::DpapiStore`]. The capture/input adapter is
//! RC-013 and the native consent UI is RC-014; both will live here.

pub mod app_window;
pub mod display;
pub mod dpapi;
pub mod elevation;
pub mod emergency;
pub mod grant;
pub mod input;
pub mod keymap;
pub mod provenance;
pub mod watchdog;
pub mod window;
