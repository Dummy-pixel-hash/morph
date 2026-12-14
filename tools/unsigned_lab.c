/* Benign ARM64 UEFI negative control. No disk, variable or network access.
 * The console is mirrored to the lab's private serial log by ArmVirtQemu.
 */
typedef unsigned long long Status;
typedef struct TextOutput TextOutput;
struct TextOutput {
    void *reset;
    Status (*print)(TextOutput *, const unsigned short *);
};
typedef struct {
    unsigned char header[24];
    void *vendor;
    unsigned int revision;
    void *input_handle, *input, *output_handle;
    TextOutput *output;
} SystemTable;

/* Keep a relocation in this loadable PE image. */
static const unsigned short *volatile line = L"MORPH UNSIGNED CONTROL RAN\r\n";
Status EfiMain(void *handle, SystemTable *system)
{
    (void)handle;
    return system->output->print(system->output, line);
}
