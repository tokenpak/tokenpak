import path from 'path';
import ts from 'typescript';

/** The messages of the compiler, in strict mode, for code of a caller of the built package. */
function problems(code: string): string[] {
  const file = path.join(__dirname, 'caller.ts');
  const options: ts.CompilerOptions = {
    strict: true,
    noEmit: true,
    skipLibCheck: true,
    esModuleInterop: true,
    target: ts.ScriptTarget.ES2020,
    module: ts.ModuleKind.CommonJS,
    moduleResolution: ts.ModuleResolutionKind.Node10,
    types: ['node'],
  };
  const host = ts.createCompilerHost(options);
  const { getSourceFile, fileExists } = host;
  const same = (name: string) => path.resolve(name) === file;
  host.fileExists = (name) => same(name) || fileExists(name);
  host.getSourceFile = (name, version, ...rest) =>
    same(name) ? ts.createSourceFile(name, code, version) : getSourceFile(name, version, ...rest);
  return ts
    .getPreEmitDiagnostics(ts.createProgram([file], options, host))
    .map((found) => ts.flattenDiagnosticMessageText(found.messageText, '\n'));
}

const CALLER = `
import { SessionRerouteError, SessionRerouteErrorDetails, parseControlPlaneError } from '../dist';
declare function showCopyButton(directive: string): void;
`;

describe('strict TypeScript callers of a reroute error', () => {
  test('the test sees a wrong type', () => {
    expect(problems(`${CALLER} showCopyButton(null);`)).toHaveLength(1);
  });

  test.each([
    [
      'the directive behind the check of retryable',
      `const err = parseControlPlaneError(402, {});
       if (err instanceof SessionRerouteError && err.retryable) {
         showCopyButton(err.bypassDirective);
       }`,
    ],
    [
      'the directive of the details',
      `export const show = (details: SessionRerouteErrorDetails) =>
         showCopyButton(details.bypassDirective);`,
    ],
    [
      'an error that the caller makes',
      `export const made = new SessionRerouteError('Paused.', {
         action: 'reroute', cacheState: 'warm', continueHorizonUsd: 1, coldStartHorizonUsd: 0.5,
         savingsUsd: 0.5, savingsPct: 50, tokensShed: 100, reasons: [],
         bypassDirective: '[TPK: reroute=skip]',
       });`,
    ],
    [
      'the literal type of retryable',
      `const err = parseControlPlaneError(402, {});
       if (err instanceof SessionRerouteError) {
         const x: true = err.retryable;
       }`,
    ],
    [
      'the check of retryable that leaves only a guard error',
      `declare function use(isHardStop: boolean): void;
       const e = parseControlPlaneError(402, {});
       if (e && !e.retryable) {
         use(e.isHardStop);
       }`,
    ],
  ])('%s still compiles', (_name, code) => {
    expect(problems(CALLER + code)).toEqual([]);
  });
});
