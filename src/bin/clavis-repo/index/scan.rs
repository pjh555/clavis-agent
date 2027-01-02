//! Extract owned syntax facts. Never keep a proc_macro span across parser threads.
use std::collections::BTreeMap;
use syn::{
    Expr, Ident, Item, Type, UseTree,
    punctuated::Punctuated,
    spanned::Spanned,
    visit::{self, Visit},
};

pub struct Definition {
    pub name: String,
    pub kind: &'static str,
    pub line: usize,
    pub end_line: usize,
    pub bytes: std::ops::Range<usize>,
}

pub struct Reference {
    pub owner: Option<String>,
    pub scope: String,
    pub spelling: String,
    pub kind: &'static str,
    pub line: usize,
    pub column: usize,
    pub receiver: Option<String>,
}

#[derive(Default)]
pub struct Facts {
    pub definitions: Vec<Definition>,
    pub references: Vec<Reference>,
    pub aliases: BTreeMap<String, Vec<String>>,
    pub error: Option<usize>,
}

struct Scanner {
    scope: String,
    receiver: Option<String>,
    owner: Option<String>,
    data: Facts,
}

pub fn file(src: &str, scope: String) -> Facts {
    let mut s = Scanner {
        scope,
        receiver: None,
        owner: None,
        data: Facts::default(),
    };
    match syn::parse_file(src) {
        Ok(ast) => s.visit_file(&ast),
        Err(e) => s.data.error = Some(e.span().start().line),
    }
    s.data
}

fn name(id: &Ident) -> String {
    id.to_string().trim_start_matches("r#").to_owned()
}
fn spelling(path: &syn::Path) -> String {
    path.segments
        .iter()
        .map(|s| name(&s.ident))
        .collect::<Vec<_>>()
        .join("::")
}

impl Scanner {
    fn define(&mut self, id: &Ident, kind: &'static str, span: proc_macro2::Span) -> String {
        let prefix = self
            .owner
            .as_ref()
            .or(self.receiver.as_ref())
            .unwrap_or(&self.scope);
        let name = format!("{prefix}::{}", name(id));
        self.data.definitions.push(Definition {
            name: name.clone(),
            kind,
            line: id.span().start().line,
            end_line: span.end().line,
            bytes: span.byte_range(),
        });
        name
    }
    fn reference(&mut self, text: String, id: &Ident, kind: &'static str) {
        let pos = id.span().start();
        self.data.references.push(Reference {
            owner: self.owner.clone(),
            scope: self.scope.clone(),
            spelling: text,
            kind,
            line: pos.line,
            column: pos.column + 1,
            receiver: self.receiver.clone(),
        });
    }
    fn imports(&mut self, prefix: &str, tree: &UseTree) {
        let (id, alias) = match tree {
            UseTree::Path(p) => {
                return self.imports(&format!("{prefix}{}::", name(&p.ident)), &p.tree);
            }
            UseTree::Group(g) => {
                for t in &g.items {
                    self.imports(prefix, t)
                }
                return;
            }
            UseTree::Name(n) => (&n.ident, None),
            UseTree::Rename(n) => (&n.ident, Some(name(&n.rename))),
            UseTree::Glob(_) => return,
        };
        let path = if id == "self" {
            prefix.trim_end_matches("::").to_owned()
        } else {
            format!("{prefix}{}", name(id))
        };
        let key = alias.unwrap_or_else(|| path.rsplit("::").next().unwrap().to_owned());
        self.reference(path.clone(), id, "import");
        // Do not leak a block-local alias into the surrounding module.
        if self.owner.is_none() {
            self.data
                .aliases
                .entry(format!("{}::{key}", self.scope))
                .or_default()
                .push(path);
        }
    }
    fn arguments(&mut self, path: &syn::Path) {
        for seg in &path.segments {
            self.visit_path_arguments(&seg.arguments)
        }
    }
}

impl<'ast> Visit<'ast> for Scanner {
    fn visit_item(&mut self, it: &'ast Item) {
        let def = match it {
            Item::Fn(x) => Some((&x.sig.ident, "fn")),
            Item::Const(x) => Some((&x.ident, "const")),
            Item::Static(x) => Some((&x.ident, "static")),
            Item::Struct(x) => Some((&x.ident, "struct")),
            Item::Enum(x) => Some((&x.ident, "enum")),
            Item::Type(x) => Some((&x.ident, "type")),
            Item::Union(x) => Some((&x.ident, "union")),
            Item::Macro(x) => x.ident.as_ref().map(|id| (id, "macro")),
            Item::Mod(x) => {
                let module = self.define(&x.ident, "mod", x.span());
                let old = std::mem::replace(&mut self.scope, module);
                visit::visit_item_mod(self, x);
                self.scope = old;
                return;
            }
            Item::Use(x) => return self.imports("", &x.tree),
            Item::Impl(x) => {
                let ty = if let Type::Path(t) = &*x.self_ty {
                    super::absolute(&self.scope, &spelling(&t.path), None)
                } else {
                    format!("{}::<impl@{}>", self.scope, x.impl_token.span.start().line)
                };
                let old = self.receiver.replace(ty);
                visit::visit_item_impl(self, x);
                self.receiver = old;
                return;
            }
            Item::Trait(x) => {
                let ty = self.define(&x.ident, "trait", x.span());
                let old = self.receiver.replace(ty);
                visit::visit_item_trait(self, x);
                self.receiver = old;
                return;
            }
            _ => None,
        };
        if let Some((id, kind)) = def {
            let name = self.define(id, kind, it.span());
            let old = self.owner.replace(name);
            visit::visit_item(self, it);
            self.owner = old;
        } else {
            visit::visit_item(self, it)
        }
    }
    fn visit_impl_item_fn(&mut self, x: &'ast syn::ImplItemFn) {
        let n = self.define(&x.sig.ident, "method", x.span());
        let old = self.owner.replace(n);
        visit::visit_impl_item_fn(self, x);
        self.owner = old;
    }
    fn visit_trait_item_fn(&mut self, x: &'ast syn::TraitItemFn) {
        let n = self.define(&x.sig.ident, "trait_fn", x.span());
        let old = self.owner.replace(n);
        visit::visit_trait_item_fn(self, x);
        self.owner = old;
    }
    fn visit_path(&mut self, p: &'ast syn::Path) {
        if let Some(s) = p.segments.last() {
            self.reference(spelling(p), &s.ident, "path")
        }
        self.arguments(p)
    }
    fn visit_expr_call(&mut self, x: &'ast syn::ExprCall) {
        if let Expr::Path(p) = &*x.func
            && let Some(s) = p.path.segments.last()
        {
            self.reference(spelling(&p.path), &s.ident, "call");
            self.arguments(&p.path);
            for arg in &x.args {
                self.visit_expr(arg)
            }
        } else {
            visit::visit_expr_call(self, x)
        }
    }
    fn visit_expr_method_call(&mut self, x: &'ast syn::ExprMethodCall) {
        let text = if matches!(&*x.receiver,Expr::Path(p) if p.path.is_ident("self")) {
            format!("Self::{}", name(&x.method))
        } else {
            name(&x.method)
        };
        self.reference(text, &x.method, "method");
        visit::visit_expr_method_call(self, x)
    }
    fn visit_macro(&mut self, m: &'ast syn::Macro) {
        // These macros take comma-separated expressions. No expansion or build scripts.
        if let Some(s) = m.path.segments.last() {
            self.reference(spelling(&m.path), &s.ident, "macro");
            if matches!(
                name(&s.ident).as_str(),
                "assert"
                    | "assert_eq"
                    | "assert_ne"
                    | "debug_assert"
                    | "format"
                    | "println"
                    | "vec"
            ) && let Ok(args) =
                m.parse_body_with(Punctuated::<Expr, syn::Token![,]>::parse_terminated)
            {
                for expr in &args {
                    self.visit_expr(expr)
                }
            }
        }
    }
}
