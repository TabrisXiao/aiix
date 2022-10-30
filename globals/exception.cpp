
#include "exception.hpp"
#include <cstdlib>
#include <string>

void runtime_exception(bool key, std::string message, std::string funcID, std::string filename, int line)
{
    message = "ERROR: "+ funcID + ": "+ message +"\n" + "    " + "File: "+filename +" ("+std::to_string(line)+")\n";
    try
    {
        if (key)
            throw std::runtime_error(message);
    }
    catch (std::runtime_error e)
    {
        std::cerr << e.what() << std::endl;
        exit(1);
    }
}