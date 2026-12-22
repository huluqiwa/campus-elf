/** C 端账号删除/撤权 API 单例（复用认证会话）。 */

import { createAccountTerminationApi } from "@campus-elf/api-client";

import { session } from "./session";

export const terminationApi = createAccountTerminationApi(session);
