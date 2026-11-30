const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');

const root = path.resolve(process.argv[2]);
const rel = file => path.relative(root, file).split(path.sep).join('/');
let ts;
for (const candidate of [path.join(root, 'node_modules', 'typescript'), process.env.REPOGUARD_TYPESCRIPT_PATH]) {
  if (!candidate) continue;
  try { ts = require(candidate); break; } catch (_) { }
}
if (!ts) {
  try { ts = createRequire(path.join(__dirname, '..', 'package.json'))('typescript'); } catch (_) { }
}
if (!ts) {
  process.stdout.write(JSON.stringify({ status: 'toolchain_missing', tool: 'typescript', edges: [], diagnostics: [] }));
  process.exit(0);
}

let options, roots;
const config = ts.findConfigFile(root, ts.sys.fileExists, 'tsconfig.json');
if (config) {
  const loaded = ts.readConfigFile(config, ts.sys.readFile);
  if (loaded.error) throw new Error(ts.flattenDiagnosticMessageText(loaded.error.messageText, '\n'));
  const parsed = ts.parseJsonConfigFileContent(loaded.config, ts.sys, path.dirname(config));
  options = { ...parsed.options, noEmit: true, allowJs: true, checkJs: true, skipLibCheck: true };
  roots = parsed.fileNames;
} else {
  options = { noEmit: true, allowJs: true, checkJs: false, skipLibCheck: true, target: ts.ScriptTarget.Latest, module: ts.ModuleKind.NodeNext, moduleResolution: ts.ModuleResolutionKind.NodeNext };
  const walk = dir => fs.readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    if (entry.isDirectory() && !['node_modules', '.git', 'dist', 'build', '.venv'].includes(entry.name)) return walk(path.join(dir, entry.name));
    if (entry.isFile() && /\.(tsx?|jsx?)$/.test(entry.name) && !entry.name.endsWith('.d.ts')) return [path.join(dir, entry.name)];
    return [];
  });
  roots = walk(root);
}
const program = ts.createProgram(roots, options);
const checker = program.getTypeChecker();
const edges = [];
const visited = new Set();
function callerName(node, source) {
  for (let n = node.parent; n && n !== source; n = n.parent) {
    if (ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n) || ts.isFunctionExpression(n) || ts.isArrowFunction(n) || ts.isConstructorDeclaration(n)) {
      return n.name ? n.name.getText(source) : '<anonymous>';
    }
  }
  return '<module>';
}
function visit(node, source) {
  if (ts.isCallExpression(node) || ts.isNewExpression(node)) {
    const signature = checker.getResolvedSignature(node);
    const declaration = signature && signature.getDeclaration();
    if (declaration && declaration.getSourceFile()) {
      const targetSource = declaration.getSourceFile();
      const target = path.resolve(targetSource.fileName);
      if (target.startsWith(root + path.sep) && !target.includes(`${path.sep}node_modules${path.sep}`)) {
        const targetName = declaration.name ? declaration.name.getText(targetSource) : node.expression.getText(source);
        const start = node.getStart(source);
        const key = `${source.fileName}:${start}:${target}:${targetName}`;
        if (!visited.has(key)) {
          visited.add(key);
          const fromLine = source.getLineAndCharacterOfPosition(start).line + 1;
          const toLine = targetSource.getLineAndCharacterOfPosition(declaration.getStart(targetSource)).line + 1;
          edges.push({ from: `${rel(source.fileName)}::${callerName(node, source)}`, to: `${rel(target)}::${targetName}`, call: node.expression.getText(source), line: fromLine, target_line: toLine, confidence: 'typescript-checker', inferred_type: checker.typeToString(checker.getTypeAtLocation(node.expression)) });
        }
      }
    }
  }
  ts.forEachChild(node, child => visit(child, source));
}
for (const source of program.getSourceFiles()) {
  const name = path.resolve(source.fileName);
  if (name.startsWith(root + path.sep) && !name.includes(`${path.sep}node_modules${path.sep}`)) visit(source, source);
}
const diagnostics = ts.getPreEmitDiagnostics(program).filter(d => d.file && path.resolve(d.file.fileName).startsWith(root + path.sep)).slice(0, 500).map(d => {
  const pos = d.file.getLineAndCharacterOfPosition(d.start || 0);
  return { file: rel(d.file.fileName), line: pos.line + 1, column: pos.character + 1, code: d.code, category: ts.DiagnosticCategory[d.category], message: ts.flattenDiagnosticMessageText(d.messageText, '\n') };
});
process.stdout.write(JSON.stringify({ status: 'completed', tool: 'typescript', config: config ? rel(config) : null, project_files: roots.length, edges, diagnostics }));
