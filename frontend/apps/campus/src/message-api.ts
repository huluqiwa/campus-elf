/** C 端消息 API 单例（复用认证会话）。 */

import { createMessagesApi } from "@campus-elf/api-client";

import { session } from "./session";

export const messageApi = createMessagesApi(session);
