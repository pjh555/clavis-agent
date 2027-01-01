//! Embeddable agent harness. Transports and embedded clients share one runtime.
#![forbid(unsafe_code)]
mod advice;
mod agent;
mod api;
mod app_server;
mod audio;
mod context;
mod domain;
mod endpoint;
mod harness;
mod memory;
mod monitor;
mod planner;
mod protocol;
mod realtime;
mod runtime;
mod skills;
mod store;
mod surfaces;
mod threads;
pub mod tools;
mod turn;
mod verification;
mod workflow;

pub use api::router;
pub use domain::{id, text};
pub use harness::{Harness, Model, ModelRequest, Run};
pub use protocol::{Progress, ToolItem};
pub use runtime::Runtime;
