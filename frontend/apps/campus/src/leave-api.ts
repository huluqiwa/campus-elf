/** C 端请假 API 单例（复用认证会话）。 */

import { createLeaveApi } from "@campus-elf/api-client";

import { session } from "./session";

export const leaveApi = createLeaveApi(session);
