"use strict";

const updates = (() => {
  let snapshot = {};
  let busy = false;
  const progress = {
    check: "Проверяем версию на GitHub…",
    status: "Проверяем резервную копию…",
    install: "Идёт установка. Оставьте приложение открытым.",
    rollback: "Восстанавливаем файлы приложения. Оставьте приложение открытым."
  };

  function showVersion(version) {
    const current = snapshot.current_version || version;
    $("#update-version").textContent = current ? "v" + current : "";
    $("#update-version").hidden = !current;
  }

  function render(data) {
    snapshot = data;
    showVersion();
    const restart = data.restart_required;
    const available = data.available_version ? "Доступна версия " + data.available_version + ". " : "";
    const copy = data.rollback_token ? "Доступна резервная копия." : "Резервной копии обновления пока нет.";
    $("#update-message").textContent = available + (data.message || copy);
    $("#update-check").hidden = restart;
    $("#update-status").hidden = restart || !!data.rollback_token;
    $("#update-install").hidden = restart || !data.install_token;
    $("#update-install").textContent = "Установить " + data.available_version;
    $("#update-rollback").hidden = restart || !data.rollback_token;
    $("#update-rollback").textContent = "Вернуть версию " + data.rollback_version;
    if (restart) toast("Закройте приложение и откройте его снова.");
  }

  async function request(action) {
    if (busy || snapshot.restart_required) return;
    busy = true;
    const message = $("#update-message");
    const previous = message.textContent;
    const buttons = $$("#source-updates button");
    buttons.forEach(button => button.disabled = true);
    try {
      const rollback = action === "rollback";
      const modify = action === "install" || rollback;
      let body = {};
      if (modify) {
        const version = rollback ? snapshot.rollback_version : snapshot.available_version;
        const token = rollback ? snapshot.rollback_token : snapshot.install_token;
        if (!token || !version) return;
        const ok = await confirmAction({
          title: (rollback ? "Вернуть версию " : "Установить версию ") + version + "?",
          message: (rollback ? "Файлы приложения будут восстановлены из локальной копии. "
            : "Приложение загрузит файлы из Veldin513/Tiktok-heart на GitHub и сохранит одну копию текущей версии. ") +
            "Профили и настройки сохранятся. После завершения потребуется перезапуск.",
          confirmLabel: rollback ? "Восстановить" : "Установить",
          danger: rollback
        });
        if (!ok) return;
        body = {token};
      }
      message.textContent = progress[action];
      const data = await api("/api/updates/" + action, {method: "POST", body: JSON.stringify(body)});
      render(data);
    } catch (error) {
      message.textContent = error.message || previous;
      if (action !== "status") {
        snapshot.install_token = "";
        $("#update-install").hidden = true;
        $("#update-status").hidden = false;
      }
    } finally {
      buttons.forEach(button => button.disabled = false);
      busy = false;
    }
  }

  function bind() {
    for (const action of Object.keys(progress)) $("#update-" + action).onclick = () => request(action);
  }
  return {bind, showVersion};
})();
