#include <systemd/sd-bus.h>
#include <systemd/sd-event.h>

#define MAX_NOTICES 128
#define NOTIFY_SERVICE "org.freedesktop.Notifications"
#define NOTIFY_PATH "/org/freedesktop/Notifications"

struct notice {
	struct notifications *owner;
	int64_t pane;
	uint32_t id;
	char *token;
};

struct notifications {
	sd_bus *bus;
	sd_event *events;
	struct notice pending[MAX_NOTICES];
	void (*activate)(void *, int64_t, const char *);
	void *data;
};

static void forget_notice(struct notice *note) {
	free(note->token);
	*note = (struct notice){0};
}

static void withdraw_notice(struct notice *note) {
	note->pane = 0;
	if (!note->id) return;                                                           
	int r = sd_bus_call_method_async(note->owner->bus, NULL, NOTIFY_SERVICE, NOTIFY_PATH,
		NOTIFY_SERVICE, "CloseNotification", NULL, NULL, "u", note->id);
	if (r < 0) fprintf(stderr, "Amux CloseNotification: %s\n", strerror(-r));
	forget_notice(note);
}

static int notice_sent(sd_bus_message *message, void *data, sd_bus_error *error) {
	struct notice *note = data;
	int r = sd_bus_message_read(message, "u", &note->id);
	if (r <= 0 || !note->id) {
		const sd_bus_error *failure = sd_bus_message_get_error(message);
		fprintf(stderr, "Amux Notify: %s\n", failure ? failure->message : "invalid notification ID");
		forget_notice(note);
	} else if (!note->pane) withdraw_notice(note);
	return 0;
}

static int notice_signal(sd_bus_message *message, void *data, sd_bus_error *error) {
	struct notifications *notes = data;
	uint32_t id;
	if (sd_bus_message_read(message, "u", &id) <= 0 || !id) return 0;
	for (size_t i = 0; i < MAX_NOTICES; i++) {
		struct notice *note = &notes->pending[i];
		if (note->id != id) continue;
		const char *value;
		const char *member = sd_bus_message_get_member(message);
		if (!strcmp(member, "NotificationClosed")) forget_notice(note);
		else if (sd_bus_message_read(message, "s", &value) > 0) {
			if (!strcmp(member, "ActivationToken")) {
				free(note->token);
				note->token = strdup(value);
			} else if (!strcmp(member, "ActionInvoked") && !strcmp(value, "default")) {
				if (note->token && *note->token) notes->activate(notes->data, note->pane, note->token);
				else fprintf(stderr, "Amux: notification daemon did not supply an activation token\n");
				forget_notice(note);
			}
		}
		break;
	}
	return 0;
}

static int notification_owner_changed(sd_bus_message *message, void *data, sd_bus_error *error) {
	struct notifications *notes = data;
	for (size_t i = 0; i < MAX_NOTICES; i++) {
		struct notice *note = &notes->pending[i];
		if (note->id) forget_notice(note);
	}
	return 0;
}

static int notifications_init(struct notifications *notes) {
	int r = sd_bus_open_user(&notes->bus);
	if (r < 0) return r;
	r = sd_event_new(&notes->events);
	if (r < 0) return r;
	r = sd_bus_attach_event(notes->bus, notes->events, 0);
	if (r < 0) return r;
	r = sd_bus_add_match(notes->bus, NULL, "type='signal',sender='org.freedesktop.DBus',"
		"interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='" NOTIFY_SERVICE "'",
		notification_owner_changed, notes);
	if (r < 0) return r;
	return sd_bus_match_signal(notes->bus, NULL, NOTIFY_SERVICE, NOTIFY_PATH, NOTIFY_SERVICE,
		NULL, notice_signal, notes);
}

static int notifications_dispatch(struct notifications *notes) {
	int r;
	do r = sd_event_run(notes->events, 0); while (r > 0);
	return r;
}

static int notifications_send(struct notifications *notes, int64_t pane, const char *title, const char *body) {
	struct notice *note = NULL;
	for (size_t i = 0; i < MAX_NOTICES; i++) {
		if (!notes->pending[i].owner) { note = &notes->pending[i]; break; }
	}
	if (!note) return -ENOSPC;
	*note = (struct notice){.owner = notes, .pane = pane};
	char source[64];
	snprintf(source, sizeof(source), "%ld:%" PRId64, (long)getpid(), pane);
	int r = sd_bus_call_method_async(notes->bus, NULL, NOTIFY_SERVICE, NOTIFY_PATH, NOTIFY_SERVICE,
		"Notify", notice_sent, note, "susssasa{sv}i", "Amux", 0u, "", title, body,
		2, "default", "Open", 1, "x-amux-source", "s", source, -1);
	if (r < 0) { forget_notice(note); return r; }
	return notifications_dispatch(notes);
}

static void notifications_finish(struct notifications *notes) {
	if (!notes->bus) return;
	for (size_t i = 0; i < MAX_NOTICES; i++) {
		if (notes->pending[i].id) withdraw_notice(&notes->pending[i]);
	}
	sd_bus_flush_close_unref(notes->bus);
	sd_event_unref(notes->events);
}
