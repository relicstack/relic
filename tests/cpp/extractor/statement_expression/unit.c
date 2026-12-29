int count;

int value(void) {
    return ({ int x = count; x; });
}

int width(void) {
    return sizeof(({ int x = count; x; }));
}

int nested(void) {
    return ({ int x = ({ 7; }); x; });
}

void empty(void) {
    ({ });
}
