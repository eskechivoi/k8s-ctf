#include <stdio.h>
#include <stdlib.h>

struct viajero {
    char nombre[32];
    unsigned int pase;
};

static void abrir(void) {
    char flag[256];
    FILE *f = fopen("/flag.txt", "r");
    if (!f || !fgets(flag, sizeof flag, f)) {
        puts("El torno está averiado. Avisa a la organización.");
        exit(1);
    }
    printf("Pase correcto. Adelante: %s\n", flag);
    fclose(f);
}

int main(void) {
    struct viajero v = {{0}, 0};

    setvbuf(stdout, NULL, _IONBF, 0);
    puts("TORNO 47 - Identifícate para pasar.");
    printf("Nombre: ");
    scanf("%s", v.nombre); /* The vulnerability: no length limit. */

    if (v.pase == 0x47474747)
        abrir();
    else
        printf("Lo siento, %.32s: sin pase no se pasa (pase = 0x%08x).\n", v.nombre, v.pase);
    return 0;
}
