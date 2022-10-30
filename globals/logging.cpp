
#include "logging.hpp"

logger *logger::getInstance()
{
    if (glogger != nullptr)
        return glogger;
    glogger = new logger(eError);
    return glogger;
}

void logger::setVerbose(level lv){
    verbose_level = lv;
}