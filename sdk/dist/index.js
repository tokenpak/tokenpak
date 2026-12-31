"use strict";
/**
 * TokenPak — TypeScript SDK for the local TokenPak TPK Control Plane (`http://127.0.0.1:8766`)
 * plus legacy HTTP compression/cache/block/telemetry service clients.
 *
 * @packageDocumentation
 *
 * @example
 * ```typescript
 * import { TokenPakControlClient } from 'tokenpak';
 *
 * const tp = new TokenPakControlClient({ sessionId: 'auth-refactor' });
 * const decision = await tp.reroute({
 *   model: 'claude-sonnet-4-6',
 *   messages: [{ role: 'user', content: 'Switch to Kubernetes ingress debugging' }],
 * });
 * console.log(decision.action, decision.savings_usd);
 * const prompt = `${await tp.tpkDirective({ maxCostUsd: 2.5 })} Continue`;
 * ```
 */
Object.defineProperty(exports, "__esModule", { value: true });
exports.VERSION = exports.TokenPakTimeoutError = exports.TokenPakConnectionError = exports.TokenPakError = exports.TokenPakHttpClient = exports.TelemetryCollector = exports.BlockRegistry = exports.CacheManager = exports.CompressionEngine = exports.prependTipDirective = exports.tipDirective = exports.prependTpkDirective = exports.tpkDirective = exports.parseRerouteHeaders = exports.parseControlPlaneError = exports.SessionRerouteError = exports.SpendGuardBlockedError = exports.TokenPakControlClient = exports.DEFAULT_PROXY_URL = void 0;
var ControlClient_1 = require("./ControlClient");
Object.defineProperty(exports, "DEFAULT_PROXY_URL", { enumerable: true, get: function () { return ControlClient_1.DEFAULT_PROXY_URL; } });
Object.defineProperty(exports, "TokenPakControlClient", { enumerable: true, get: function () { return ControlClient_1.TokenPakControlClient; } });
Object.defineProperty(exports, "SpendGuardBlockedError", { enumerable: true, get: function () { return ControlClient_1.SpendGuardBlockedError; } });
Object.defineProperty(exports, "SessionRerouteError", { enumerable: true, get: function () { return ControlClient_1.SessionRerouteError; } });
Object.defineProperty(exports, "parseControlPlaneError", { enumerable: true, get: function () { return ControlClient_1.parseControlPlaneError; } });
Object.defineProperty(exports, "parseRerouteHeaders", { enumerable: true, get: function () { return ControlClient_1.parseRerouteHeaders; } });
Object.defineProperty(exports, "tpkDirective", { enumerable: true, get: function () { return ControlClient_1.tpkDirective; } });
Object.defineProperty(exports, "prependTpkDirective", { enumerable: true, get: function () { return ControlClient_1.prependTpkDirective; } });
Object.defineProperty(exports, "tipDirective", { enumerable: true, get: function () { return ControlClient_1.tipDirective; } });
Object.defineProperty(exports, "prependTipDirective", { enumerable: true, get: function () { return ControlClient_1.prependTipDirective; } });
var CompressionEngine_1 = require("./CompressionEngine");
Object.defineProperty(exports, "CompressionEngine", { enumerable: true, get: function () { return CompressionEngine_1.CompressionEngine; } });
var CacheManager_1 = require("./CacheManager");
Object.defineProperty(exports, "CacheManager", { enumerable: true, get: function () { return CacheManager_1.CacheManager; } });
var BlockRegistry_1 = require("./BlockRegistry");
Object.defineProperty(exports, "BlockRegistry", { enumerable: true, get: function () { return BlockRegistry_1.BlockRegistry; } });
var TelemetryCollector_1 = require("./TelemetryCollector");
Object.defineProperty(exports, "TelemetryCollector", { enumerable: true, get: function () { return TelemetryCollector_1.TelemetryCollector; } });
var client_1 = require("./client");
Object.defineProperty(exports, "TokenPakHttpClient", { enumerable: true, get: function () { return client_1.TokenPakHttpClient; } });
var types_1 = require("./types");
Object.defineProperty(exports, "TokenPakError", { enumerable: true, get: function () { return types_1.TokenPakError; } });
Object.defineProperty(exports, "TokenPakConnectionError", { enumerable: true, get: function () { return types_1.TokenPakConnectionError; } });
Object.defineProperty(exports, "TokenPakTimeoutError", { enumerable: true, get: function () { return types_1.TokenPakTimeoutError; } });
/** Package version */
exports.VERSION = '1.0.0';
//# sourceMappingURL=index.js.map